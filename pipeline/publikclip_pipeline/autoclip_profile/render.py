"""Render for the autoclip profile: one ffmpeg pass per clip, single or storyline.

Graph (N segments, each its own `-ss/-t` input and its own director trajectory):

    [k:v] sendcmd -> crop -> scale to the picture -> fps     (per segment)
    [k:a] aresample -> short edge fades at joins             (per segment)
    concat (N > 1)  -> optional loop cross-fade (SPEC 3d)
                    -> layout bands (HS9): the picture over a blurred copy of itself
                    -> inserts (HS7) -> subtitles burn (captions + headline + credit, one .ass) -> emoji of the headline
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
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from ..camera import layouts, tiles
from ..edits.timeline import TimeRemap
from ..jobs.queue import StageContext, StageError, read_checkpoint, whole_file
from ..render import ffmpeg_bin, qc as qc_mod, renderer
from ..render.evidence import file_sha256, write_render_evidence
from . import accents, cards, guard, headline, inserts, loop, originality as orig, phash, probe as probe_mod, retention as retention_mod
from . import screen_plan, speech_captions, tighten as tighten_mod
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
    if not (hook and hook.get("archetype") in cards.HOOK_LOOKS and str(hook.get("text", "")).strip()):
        return False
    if hook.get("exact"):
        return True
    return not contains_meta_leak(hook.get("text"))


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
    screen: screen_plan.Screen | None = None,
    mask_swears: bool = True,
    keep_exact: Sequence[str] = (),
    lyric_keep_exact: Sequence[str] | None = None,
) -> str:
    """The .ass for a whole clip: the captions (HS12) at the places of `screen`, or at their usual height
    without it, then the hook text, the card right after it (`drawn_card`; at the same time only
    when `allow_stacked_cards` is explicitly True) and optional credit."""
    from ..captions import ass as ass_mod

    total = float(unit["duration"])
    look = screen.look if screen is not None else speech_captions.HOUSE
    cap_keep = keep_exact if lyric_keep_exact is None else lyric_keep_exact
    if screen is not None:
        captions, shots = screen.captions, screen.shots
    else:
        captions, shots = speech_captions.chunk(
            screen_plan.flat_words(segments_words, unit["segments"]), look, total,
            mask_swears=mask_swears, keep_exact=cap_keep,
        ), []
    head = ass_mod._header(look)  # noqa: SLF001
    dialogue: list[str] = speech_captions.dialogues(
        captions, shots, look, mask_swears=mask_swears, keep_exact=cap_keep,
    )
    offset = 0.0
    for seg, evs in zip(unit["segments"], segments_events):
        if burn_event_tags:
            doc = ass_mod.build_ass([], evs, preset_name=preset, emoji_ok=emoji_ok)
            dialogue += shift_dialogues(doc, offset)
        offset += seg["end"] - seg["start"]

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
        # to the very last frame: ASS times are hundredths of a second
        hook_end = hook["end"] if float(hook["end"]) < total - 0.05 else total + 0.2
        hook_is_exact = bool(hook.get("exact") or unit.get("exact_hook"))
        lines += cards.hook_dialogue(
            hook["text"], hook["archetype"], hook["start"], hook_end,
            center_y=int(hook.get("center_y") or cards.HOOK_CENTER_Y), size=hook.get("size"), rows=hook.get("rows"),
            emoji=len(hook.get("emoji") or []),
            mask=not hook_is_exact, mask_swears=mask_swears, keep_exact=keep_exact,
        )
    if card_span:
        min_top = None
        if has_valid_hook and allow_stacked and card_span[0] < float(hook["end"]):
            min_top = cards.layout_of(hook)["bottom"] + 30
        card_lines, _ = cards.card_dialogue(
            card["text"], style, card_span[0], card_span[1], min_top=min_top, center_y=card.get("center_y"),
            mask_swears=mask_swears, keep_exact=keep_exact,
        )
        lines += card_lines
    if active_callouts:
        lines += retention_mod.callout_dialogues(active_callouts, mask_swears=mask_swears, keep_exact=keep_exact)
    if track and track.get("text"):
        track_lines, _ = cards.track_dialogue(
            track["text"], track["start"], track["end"], mask_swears=mask_swears, keep_exact=keep_exact,
        )
        lines += track_lines
    if credit_text:
        lines.append(cards.credit_dialogue(credit_text, 0.0, total, mask_swears=mask_swears, keep_exact=keep_exact))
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


def _over_blur(v_in: str, v_out: str, shape: float, top: int, tag: str, front: str = "") -> list[str]:
    """`v_in` (width over height: `shape`) over a blurred and lit copy of itself that fills the screen (HS17)."""
    w, h = layouts.WIDTH, layouts.HEIGHT
    small_h = 320
    small_w = int(math.ceil(small_h * shape / 2) * 2)
    return [
        f"[{v_in}]split=2[{tag}_front][{tag}_back]",
        f"[{tag}_back]scale={small_w}:{small_h}:flags=area,crop={small_h * w // h // 2 * 2}:{small_h},gblur=sigma=9:steps=2,"
        f"format=yuv420p,lutyuv=y={16 + 219 * layouts.DARKEST - 16 * layouts.SHARE:.2f}+{layouts.SHARE}*val:"
        f"u=128+{layouts.SHARE * layouts.COLOR:.3f}*(val-128):v=128+{layouts.SHARE * layouts.COLOR:.3f}*(val-128),"
        f"scale={w}:{h}:flags=bicubic,setsar=1[{tag}_cover]",
        *([f"[{tag}_front]{front}[{tag}_sharp]"] if front else []),
        f"[{tag}_cover][{tag}_{'sharp' if front else 'front'}]overlay=x=0:y={top}:format=auto[{v_out}]",
    ]


def layout_filters(v_in: str, v_out: str, layout: str, tag: str = "bd") -> list[str]:
    """The layouts tall and bands (HS9): the picture at its place, over a blurred and lit copy of itself that fills the screen."""
    top, tall = layouts.picture(layout)
    return _over_blur(v_in, v_out, layouts.WIDTH / tall, top, tag)


def _whole_spans(traj: dict, src_h: int, source_fps: float | None) -> list[tuple[float, float]]:
    """When the clip shows the whole width of the source (a video call without a usable tile), on the clock of the source."""
    frames, fps = traj["frames"], _fps_of(traj)
    cuts = (traj.get("meta") or {}).get("picture_cuts")
    marks = [tiles.is_whole(f, src_h) for f in frames]
    out: list[tuple[float, float]] = []
    for i, on in enumerate(marks):
        if on and (i == 0 or not marks[i - 1]):
            end = next((k for k in range(i, len(marks)) if not marks[k]), None)
            out.append((renderer.change_time(i, fps, cuts, source_fps),
                        1e6 if end is None else renderer.change_time(end, fps, cuts, source_fps)))
    return out


def _with_whole(v_in: str, picture: str, layout: str, spans: list[tuple[float, float]], src_w: int, src_h: int, tag: str,
                v_out: str) -> list[str]:
    """One source, shown on the full screen: `picture` (crop and scale) in the layout, and in `spans` its whole width over
    a blurred copy."""
    top, tall = layouts.picture(layout)
    high = int(round(layouts.WIDTH * src_h / src_w / 2)) * 2
    out = [f"[{v_in}]split=2[{tag}_a][{tag}_b]", f"[{tag}_a]{picture}[{tag}_pic]"]
    if layout != layouts.FULL:
        out += layout_filters(f"{tag}_pic", f"{tag}_usual", layout, f"{tag}_bd")
    else:
        out.append(f"[{tag}_pic]null[{tag}_usual]")
    out += _over_blur(f"{tag}_b", f"{tag}_wide", src_w / src_h, top + (tall - high) // 2, f"{tag}_wh",
                      f"scale={layouts.WIDTH}:{high}:flags=lanczos,setsar=1")
    when = "+".join(f"gte(t,{a:.4f})*lt(t,{b:.4f})" for a, b in spans) or "0"
    return [*out, f"[{tag}_usual][{tag}_wide]overlay=x=0:y=0:format=auto:enable='{when}'[{v_out}]"]


def full_picture_problem(trajectories: list[dict], src_h: int) -> str | None:
    """Reject a full-only crop before rendering if the camera needed a wide fallback or cut the tracked face."""
    for track in trajectories:
        meta = track.get("meta") or {}
        if layouts.of(track) != layouts.FULL or any(tiles.is_whole(f, src_h) for f in track["frames"]):
            return "Full screen is required and a shot needs the whole source width."
        if float(meta.get("face_cut_s") or 0) > 0:
            return "Full screen would crop the speaker out of a shot."
    return None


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
    loop_fade: bool = True,
    voice_wav: Path | None = None,
    voice_start: float = 0.0,
    voice_s: float = 0.0,
    drop: list | None = None,
    keep_ranges: list | None = None,
    shot_cuts: list[int] | tuple[int, ...] = (),
    visual_overlays: list[dict] | None = None,
    sfx_cues: list[retention_mod.SfxCue] | None = None,
    spoken: list[tuple[float, float]] | None = None,
    graphics: list[accents.Graphic] | None = None,
    stickers: list[dict] | None = None,
    source_fps: float | None = None,
    max_fps: float = 60.0,
    preserve_source_fps: bool = False,
    x264_crf: int | None = None,
    timeout: float = 1800.0,
    require_full: bool = False,
    edit_overlays: list[dict] | None = None,
    music_beat_plan: dict | None = None,
) -> dict:
    """Render one clip (all its segments) into `out_path` and return the record of its loudness (HS6). `drop` holds (start_s, end_s) intervals
    of the first segment whose frames are removed (single-frame flashes, and shots held to keep
    the cut pace); the `fps` filter then repeats the frame before each gap. `keep_ranges` applies
    tightening jump cuts on a single-segment unit while keeping one continuous camera crop. `stickers`
    ({path, x, y, size, start, end}) are drawn over the texts. The layout is that of the trajectories."""
    if require_full:
        visual_overlays = None
        problem = full_picture_problem(trajectories, src_h)
        if problem:
            raise StageError(problem)
        full_box = (layouts.WIDTH // 2, layouts.HEIGHT // 2, layouts.WIDTH, layouts.HEIGHT)
        if any(inserts.is_insert(g) and (g.x, g.y, g.w, g.h) != full_box for g in graphics or ()):
            raise StageError("Full screen is required and an insert does not fill the screen.")
    n = len(segments)
    traj_fps = _fps_of(trajectories[0])
    layout = layouts.of(trajectories[0])
    picture_h = layouts.picture(layout)[1]
    usual_box = [renderer.default_crop_box(src_w, src_h, layouts.aspect(layout))]
    detected_fps = source_fps if source_fps is not None else renderer.probe_source_fps(media_path)
    out_fps = renderer.resolve_output_fps(detected_fps, traj_fps, max_fps=max_fps, preserve_source_fps=preserve_source_fps)
    wide = [_whole_spans(t, src_h, detected_fps) for t in trajectories]
    any_wide = any(wide)          # then every part is put on the screen before the parts are joined

    def crops(frames: list) -> list:
        shown = [usual_box[0] if tiles.is_whole(f, src_h) else b for f, b in zip(frames, renderer.crop_boxes(frames, src_w, src_h))]
        return shown or usual_box

    has_cuts = bool(n == 1 and keep_ranges and len(keep_ranges) > 1)
    beat_spans = list((music_beat_plan or {}).get("spans") or []) if (
        n == 1 and isinstance(music_beat_plan, dict) and music_beat_plan.get("enabled")
    ) else []
    cmd_files: list[Path] = []
    args: list[str] = [ffmpeg_bin.ffmpeg(), "-y", "-v", "error"]
    chains: list[str] = []

    if beat_spans:
        # Beat-locked music-video assembly (TS10-TS13):
        # Always full-bleed 9:16 (never letterbox bands on a music video!).
        layout = layouts.FULL
        picture_h = renderer.OUT_H
        seg0 = segments[0]
        total = float(seg0["end"]) - float(seg0["start"])
        args += ["-ss", f"{float(seg0['start']):.3f}", "-t", f"{total:.3f}", "-i", media_path]
        chains.append("[0:a]aresample=48000,asetpts=PTS-STARTPTS[ac]")
        for k_sp, sp in enumerate(beat_spans):
            s_a = max(0.0, float(sp["src_start"]))
            s_b = max(s_a + 0.05, float(sp["src_end"]))
            s_dur = max(0.05, s_b - s_a)
            cw, ch, cx, cy = [int(v) for v in sp["crop"]]
            in_idx = k_sp + 1
            args += ["-ss", f"{s_a:.3f}", "-t", f"{s_dur:.3f}", "-i", media_path]
            flt = (
                f"[{in_idx}:v]crop=w={cw}:h={ch}:x={cx}:y={cy},"
                f"scale={renderer.OUT_W}:{renderer.OUT_H}:flags=lanczos,setsar=1,"
                f"fps={out_fps:g},setpts=PTS-STARTPTS"
            )
            if sp.get("shadow_lift"):
                # Subtle cinema shadow-lift on moody dark-graded shots so performer faces pop on phones
                flt += ",eq=gamma=1.20:brightness=0.03:contrast=1.05"
            if sp.get("flash"):
                # Crisp 2-frame beat flash on major beat transitions (subtle brightness/contrast pop)
                flt += ",eq=brightness=0.14:contrast=1.06:enable='lt(t,0.085)'"
            flt += f"[vb{k_sp}]"
            chains.append(flt)
        chains.append(
            "".join(f"[vb{k_sp}]" for k_sp in range(len(beat_spans)))
            + f"concat=n={len(beat_spans)}:v=1:a=0,fps={out_fps:g},trim=duration={total:.3f},setpts=PTS-STARTPTS[vc]"
        )
        v_in, a_in = "vc", "ac"
    elif has_cuts:
        seg, traj = segments[0], trajectories[0]
        ranges = [(float(a), float(b)) for a, b in keep_ranges]
        total = sum(b - a for a, b in ranges)
        dur = seg["end"] - seg["start"]
        args += ["-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", media_path]
        meta = traj.get("meta") or {}
        still = meta.get("camera") == "still"
        if still:  # no slides, at joins neither (HS4)
            frames = traj["frames"]
        else:
            remap = TimeRemap(ranges)
            frames = remap.remap_trajectory(traj["frames"], traj_fps, float(seg["start"]))
            frames = ease_crop_at_joins(
                frames, ranges, traj_fps, shot_cuts, float(seg["start"])
            )
        boxes = crops(frames)
        cmd_path = out_path.with_suffix(".s0.cmd")
        cmd_path.write_text("\n".join(renderer.sendcmd_lines(
            boxes, traj_fps, target="crop@c0", picture_cuts=meta.get("picture_cuts"), source_fps=detected_fps)) + "\n")
        cmd_files.append(cmd_path)
        w0, h0, x0, y0 = boxes[0]
        m = len(ranges)
        crop_and_scale = (
            f"sendcmd=f={renderer._q(str(cmd_path))},crop@c0=w={w0}:h={h0}:x={x0}:y={y0},"  # noqa: SLF001
            f"scale={renderer.OUT_W}:{picture_h}:flags=lanczos,setsar=1"
        )
        # A still crop is cut before the joins, on the clock of the source: it changes with the very frame of a picture cut.
        if any_wide:
            chains += _with_whole("0:v", crop_and_scale, layout, wide[0], src_w, src_h, "w0", "vw0")
            chains.append(f"[vw0]split={m}" + "".join(f"[vs{r}]" for r in range(m)))
        else:
            chains.append(f"[0:v]{crop_and_scale + ',' if still else ''}split={m}" + "".join(f"[vs{r}]" for r in range(m)))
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
        chains.append(f"[vj]{'' if still else crop_and_scale + ','}fps={out_fps:g}[vc]")
        v_in, a_in = "vc", "ac"
    else:
        total = sum(s["end"] - s["start"] for s in segments)
        for k, (seg, traj) in enumerate(zip(segments, trajectories)):
            dur = seg["end"] - seg["start"]
            args += ["-ss", f"{seg['start']:.3f}", "-t", f"{dur:.3f}", "-i", media_path]
            boxes = crops(traj["frames"])
            cmd_path = out_path.with_suffix(f".s{k}.cmd")
            cmd_path.write_text("\n".join(renderer.sendcmd_lines(
                boxes, _fps_of(traj), target=f"crop@c{k}", picture_cuts=(traj.get("meta") or {}).get("picture_cuts"),
                source_fps=detected_fps)) + "\n")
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
            crop_and_scale = (
                f"sendcmd=f={renderer._q(str(cmd_path))},crop@c{k}=w={w0}:h={h0}:x={x0}:y={y0},"  # noqa: SLF001
                f"scale={renderer.OUT_W}:{picture_h}:flags=lanczos,setsar=1"
            )
            if any_wide:
                chains.append(f"[{k}:v]{pre}null[vp{k}]")
                chains += _with_whole(f"vp{k}", crop_and_scale, layout, wide[k], src_w, src_h, f"w{k}", f"vw{k}")
                chains.append(f"[vw{k}]{fps_tail}[v{k}]")
            else:
                chains.append(f"[{k}:v]{pre}{crop_and_scale},{fps_tail}[v{k}]")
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

    next_input_idx = (1 + len(beat_spans)) if beat_spans else (1 if has_cuts else n)
    if layout != layouts.FULL and not any_wide:
        chains += layout_filters(v_in, "vband", layout)
        v_in = "vband"
    if loop_clip and loop_fade:
        chains += loop.loop_video_filters(v_in, "vl", total, out_fps)
        v_in = "vl"

    # Optional B-roll overlays composited BEFORE subtitles= so captions always render on top.
    for k_ov, ov in enumerate([*(visual_overlays or []), *(edit_overlays or [])]):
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

    for k_gr, graphic in enumerate(graphics or []):  # under the captions, like the overlays above
        draw = inserts if inserts.is_insert(graphic) else accents
        more_args, more_chains = draw.overlay_filters(next_input_idx, k_gr, graphic, out_fps, v_in, f"vgr{k_gr}")
        next_input_idx += 1
        args += more_args
        chains += more_chains
        v_in = f"vgr{k_gr}"

    if ass_path is not None:
        sub = f"subtitles=filename={renderer._q(str(ass_path))}"  # noqa: SLF001
        if fonts_dir is not None:
            sub += f":fontsdir={renderer._q(str(fonts_dir))}"  # noqa: SLF001
        chains.append(f"[{v_in}]{sub}[vtext]")
        v_in = "vtext"
    for k_st, st in enumerate(stickers or []):
        args += ["-i", str(st["path"])]
        chains.append(f"[{next_input_idx}:v]scale={int(st['size'])}:{int(st['size'])}:flags=lanczos,format=rgba[st{k_st}]")
        # a picture has one frame; overlay goes on with it to the end
        chains.append(f"[{v_in}][st{k_st}]overlay=x={int(st['x'])}:y={int(st['y'])}:eof_action=repeat"
                      f":enable='between(t,{st['start']:.3f},{st['end']:.3f})'[vst{k_st}]")
        next_input_idx += 1
        v_in = f"vst{k_st}"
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

    if loop_clip:
        a_chain.append(loop.loop_audio_filter(total))
    a_chain.append(renderer.loudness_filters(lufs, true_peak))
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
        "-c:a", "aac", "-aac_tns", "0", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", "-map_metadata", "-1",
        # frame removal, padding and the loudness filter's tail after a join concat must not stretch the clip
        *(["-t", f"{total:.3f}"] if drop or has_cuts else []),
    ]
    with whole_file(out_path) as tmp:
        try:
            proc = ffmpeg_bin.run(
                [*args, str(tmp)],
                min(timeout, renderer.encode_limit_s(total)),
                "Rendering the clip",
                capture_output=True,
                text=True,
            )
        finally:
            for f in cmd_files:
                f.unlink(missing_ok=True)
        if proc.returncode != 0:
            raise RuntimeError(f"Render failed: {(proc.stderr or '')[-800:]}")
        loud = renderer.settle_loudness(tmp, lufs, true_peak)
        if sfx_cues:      # last, so that nothing changes their level against the speech any more (HS6)
            loud, laid, left_out = accents.lay_on(tmp, sfx_cues, spoken or [], lufs, true_peak, loud)
            loud = {**loud, "effects": laid, "effects_left_out": left_out}
    return loud


def _fade_is_clean(pieces, trajs: list[dict], total: float) -> bool:
    """May the end of a clip fade into its first picture? Not with a face in either of them: that shows two faces in one
    (HS13). When nobody looked for faces it is a hard cut too."""
    if any((t.get("meta") or {}).get("faces") is None for t in trajs):
        return False
    first = accents.faces_by_frame(pieces, trajs, 0.0, 0.05)
    last = accents.faces_by_frame(pieces, trajs, max(0.0, total - loop.LOOP_XFADE_S - 0.05), total)
    return first is not None and last is not None and not any([*first, *last])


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
                speaker=rw.get("speaker"),
            )
        )
    return out


def cut_words(words_all: list[dict], segs: list[dict], keep_ranges: list | None, rms, grid: float) -> list[list]:
    """The caption words of every segment on the clock of the finished segment, stressed ones marked. The camera stage
    plans with the same words as the render."""
    from ..captions import ass as ass_mod

    tightened = len(segs) == 1 and keep_ranges and len(keep_ranges) > 1
    out = []
    for seg in segs:
        raw_ws = [w for w in words_all if seg["start"] <= w["start"] < seg["end"]]
        ws = [
            ass_mod.Word(
                text=w["word"], start=round(w["start"] - seg["start"], 3),
                end=round(min(w["end"], seg["end"]) - seg["start"], 3), speaker=w.get("speaker"),
            )
            for w in raw_ws
        ]
        ass_mod.mark_emphasis(ws, rms, grid, clip_start=seg["start"])
        if tightened:
            rplan = tighten_mod.plan_from_keep_ranges(keep_ranges, seg["start"], seg["end"])
            ws = _remap_words_with_emphasis(raw_ws, ws, float(seg["end"]), rplan)
        out.append(ws)
    return out


def run_render(ctx: StageContext) -> dict:
    """The render stage body for the autoclip profile (called from RenderStage.run)."""
    import numpy as np

    from ..captions import ass as ass_mod
    from ..captions import burned_detect
    from .stage import _opening_in_cut, options_fingerprint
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
    # A restyle fills the folder that the checkpoint does not name so a stop keeps prior clips whole.
    now = read_checkpoint(ctx.job, "render", 1) or {}
    in_use = {Path(o["path"]).parent.name for o in now.get("outputs", [])}
    out_dir = ctx.job_dir / ("clips-2" if "clips" in in_use else "clips")
    out_dir.mkdir(exist_ok=True)
    outputs: list[dict] = []
    excluded: list[dict] = []
    render_rejected: dict[str, dict] = {}
    require_full = opts.picture_layout == layouts.FULL
    seen_hashes: list[str] = list(opts.known_phashes)
    pictures_used: list[str] = []      # by the clips made so far, in the order in which they show (HS7)
    twins = guard.same_footage(plan.get("order", []), plan["units"])       # HS2: also of a selection that was saved earlier
    order = [i for i in plan.get("order", []) if int(i) not in twins]
    for i, stays in twins.items():
        ctx.emit(-1, f"autoclip: clip {i} is left out, it shares more than {guard.SHARED_MAX_S:g} s of footage with clip {stays}.")
    for n_done, i in enumerate(order):
        unit = plan["units"][str(i)]
        if not opts.info_card and unit.get("card"):
            unit = cards.with_card(unit, None)  # HS1: whatever the plan says
        ctx.emit(n_done / max(1, len(order)), f"Rendering clip {n_done + 1}/{len(order)}…")
        segs = unit["segments"]
        trajs = []
        for s in range(len(segs)):
            key = str(i) if s == 0 else f"{i}.{s}"
            path = camera["trajectories"].get(key)
            if not path or not Path(path).exists():
                raise StageError(f"autoclip: no camera trajectory for clip {i} segment {s}.")
            trajs.append({"clip_start": float(segs[s]["start"]), **json.loads(Path(path).read_text(encoding="utf-8"))})

        why = full_picture_problem(trajs, src_h) if require_full else None
        if opts.hook_first and not _opening_in_cut(unit):
            why = why or "The required spoken hook and its context do not survive the cut."
        if why:
            render_rejected[str(i)] = {"reasons": [why], "at": "render"}
            continue

        keep_ranges = unit.get("keep_ranges")
        has_cuts = bool(len(segs) == 1 and keep_ranges and len(keep_ranges) > 1)
        shot_cuts: list[int] = []
        seg_words = cut_words(words_all, segs, keep_ranges, rms, grid)
        seg_events = []
        if has_cuts:
            seg = segs[0]
            shot_cuts = _shot_cut_frames(
                scene_times, float(seg["start"]), float(seg["end"]), _fps_of(trajs[0])
            )
            rplan = tighten_mod.plan_from_keep_ranges(keep_ranges, seg["start"], seg["end"])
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
        if music_unit and not finished_unit:
            from ..music import lyrics as music_lyrics

            rel_seg_words: list[list] = []
            for seg in segs:
                verified = music_lyrics.filter_reliable_lyric_words(
                    diarize.get("segments") or [],
                    clip_start=float(seg["start"]),
                    clip_end=float(seg["end"]),
                )
                ws = [
                    ass_mod.Word(
                        text=w["word"],
                        start=round(float(w["start"]) - float(seg["start"]), 3),
                        end=round(min(float(w["end"]), float(seg["end"])) - float(seg["start"]), 3),
                        speaker=None,
                    )
                    for w in verified
                ]
                ass_mod.mark_emphasis(ws, rms, grid, clip_start=float(seg["start"]))
                # Fill any dead screen gap >= 2.2s after the opening hook with beat-timed text (never invented lyrics)
                hook_ov = unit.get("hook_overlay") if isinstance(unit.get("hook_overlay"), dict) else {}
                hook_end = float(hook_ov.get("end") or 3.6) if hook_ov else 0.5
                seg_dur = float(seg["end"]) - float(seg["start"])
                beat_cues = music_lyrics.build_beat_text_words(
                    seg_dur,
                    unit.get("beats_rel") or [],
                    ws,
                    hook_end_s=min(seg_dur, hook_end),
                    artist=str(unit.get("track_artist") or opts.track_artist or ""),
                    song=str(unit.get("track_song") or opts.track_song or ""),
                )
                for bw in beat_cues:
                    ws.append(
                        ass_mod.Word(
                            text=bw["word"],
                            start=float(bw["start"]),
                            end=float(bw["end"]),
                            emphasized=True,
                            speaker=None,
                        )
                    )
                ws.sort(key=lambda w: (w.start, w.end))
                rel_seg_words.append(ws)
            seg_words = rel_seg_words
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
        must_keep_hook = bool(
            opts.required_hooks
            or opts.hook_must_contain
            or (isinstance(unit.get("hook_overlay"), dict) and unit["hook_overlay"].get("exact"))
        )
        if suppress_captions and burned.band_y and burned.band_y[0] < 0.30:
            # Rare top-band burned text: avoid colliding top hook/card, unless a required hook must stay on screen (HS24)
            if not must_keep_hook:
                unit_for_ass["hook_overlay"] = None
            unit_for_ass["card"] = None
        # The record says what the picture shows (CARD2). Changes nothing for a card that was planned here and is drawn.
        no_card_reason = None
        if unit.get("card") or "card" in (unit.get("layer_types") or []):
            card_span = drawn_card(unit_for_ass) if captions_ok else None
            unit = cards.with_card(unit, card_span)
            unit_for_ass["card"] = unit["card"]
            if opts.info_card and card_span is None and unit.get("needs_context") and not unit.get("storyline"):
                no_card_reason = "needs_context_no_card"  # refused as in planning (stage._layers)

        callouts = (
            retention_mod.extract_keyword_callouts(
                seg_words_for_ass,
                unit_for_ass,
                float(unit["duration"]),
                max_callouts=3,
            )
            if not require_full and opts.keyword_callouts and not non_speech_unit and burned_cap_words > 0
            else []
        )
        visual_overlays = retention_mod.resolve_visual_overlays(
            unit,
            ctx.job_dir,
            enabled=bool(not require_full and opts.visual_overlays and not non_speech_unit and not finished_unit),
            max_overlays=opts.max_visual_overlays,
            clip_duration=float(unit["duration"]),
        )

        hook_drawn = captions_ok and _valid_hook(unit_for_ass)
        if must_keep_hook and not hook_drawn:
            render_rejected[str(i)] = {"reasons": ["required_hook_not_drawn"], "at": "render"}
            continue
        pieces = accents.pieces_of(segs, keep_ranges if has_cuts else None)
        flat_words = screen_plan.flat_words(seg_words, segs)
        hook_overlay = dict(unit_for_ass["hook_overlay"]) if hook_drawn else None
        emoji_left_out: list[str] = []
        if hook_overlay is not None:
            emoji_left_out = screen_plan.emoji_files(hook_overlay)[1]
            if emoji_left_out:      # a broken picture leaves no gap in the label (HS8)
                hook_overlay["emoji"] = [c for c in hook_overlay["emoji"] if c not in emoji_left_out]
            orig_hook_text = hook_overlay.get("text") if isinstance(hook_overlay.get("text"), str) else None
            is_exact_hook = bool(hook_overlay.get("exact") or opts.required_hooks)
            if orig_hook_text is not None and not is_exact_hook:
                hook_overlay["text"] = headline.quote_if_fits(
                    orig_hook_text,
                    hook_overlay.get("emoji") or (),
                    size=hook_overlay.get("size"),
                    rows=hook_overlay.get("rows"),
                    center_y=hook_overlay.get("center_y"),
                )
        else:
            orig_hook_text = None
        layout = layouts.of(trajs[0])
        punch_at = None if non_speech_unit else accents.punch_time(words_all, pieces, segs, unit.get("payoff_end"), curves)
        screen = screen_plan.arrange(
            unit, flat_words, trajs, pieces, opts, hook=hook_overlay, captions=bool(captions_ok and burned_cap_words),
            burned=(0.0, burned.band_y[0] * 1920 - 20, 1080.0, burned.band_y[1] * 1920 + 20) if burned.band_y else None,
            layout=layout, last_resort=True, punch_at=punch_at, used=pictures_used,
        )
        # HS23: if adding quotation marks caused placement to break size or line limits, fall back to unquoted text.
        if (
            hook_overlay is not None
            and orig_hook_text is not None
            and hook_overlay.get("text") != orig_hook_text
            and screen.hook is not None
        ):
            from . import cards as cards_mod

            orig_geo = cards_mod.hook_layout(
                orig_hook_text,
                int(screen.hook.get("center_y") or cards_mod.HOOK_CENTER_Y),
                hook_overlay.get("size"),
                hook_overlay.get("rows"),
                len(hook_overlay.get("emoji") or ()),
            )
            placed_rows = int(screen.hook.get("rows") or len(cards_mod.layout_of(screen.hook)["lines"]))
            placed_size = int(screen.hook.get("size") or cards_mod.layout_of(screen.hook)["size"])
            if (
                placed_rows > 3
                or (placed_rows > 2 and len(orig_geo["lines"]) <= 2)
                or placed_size < int(cards_mod.HOOK_SIZE * 0.6)
            ):
                hook_overlay["text"] = orig_hook_text
                screen = screen_plan.arrange(
                    unit, flat_words, trajs, pieces, opts, hook=hook_overlay,
                    captions=bool(captions_ok and burned_cap_words),
                    burned=(0.0, burned.band_y[0] * 1920 - 20, 1080.0, burned.band_y[1] * 1920 + 20) if burned.band_y else None,
                    layout=layout, last_resort=True, punch_at=punch_at, used=pictures_used,
                )
        if require_full:
            why = screen_plan.full_picture_text_problem(screen, opts.credit_text, captions_ok, float(unit["duration"]))
            if why:
                render_rejected[str(i)] = {"reasons": [why], "at": "render"}
                continue
        hook_faces = screen.hook_faces
        stickers = []
        made_files: list[Path] = []
        if hook_drawn:
            placed_hook = dict(screen.hook)
            if music_unit and int(placed_hook.get("center_y") or 340) > 620:
                placed_hook["center_y"] = 340
                placed_hook["size"] = max(int(placed_hook.get("size") or 68), 68)
            unit_for_ass["hook_overlay"] = placed_hook
            unit = {**unit, "hook_overlay": placed_hook}
            stop = float(unit["duration"]) + 1.0 if float(screen.hook["end"]) >= float(unit["duration"]) - 0.05 else float(screen.hook["end"])
            for k_em, (p, x, y, s) in enumerate(screen_plan.emoji_files(screen.hook)[0]):
                dest = out_dir / f"clip_{i:02d}_emoji_{k_em}.png"
                drawn_p = headline.ensure_emoji_contrast(p, s, dest)
                if drawn_p == dest:
                    made_files.append(dest)
                stickers.append({"path": drawn_p, "x": x, "y": y, "size": s, "start": float(screen.hook["start"]), "end": stop})
        graphics: list[accents.Graphic] = []
        graphics_left_out: list[str] = []
        named = screen.named
        source_fps = (ingest.get("probe") or {}).get("fps")
        if screen.pictures and source_fps is None:
            source_fps = renderer.probe_source_fps(media)
        for picture in screen.pictures:
            try:
                graphics.append(inserts.make(picture, out_dir, renderer.resolve_output_fps(source_fps, max_fps=opts.output_fps_cap)))
                made_files.append(graphics[-1].path)
            except Exception as err:  # noqa: BLE001 - a picture is never worth the clip (HS8)
                graphics_left_out.append(f"{picture.name}: {type(err).__name__}: {err}"[:200])
                named = inserts.refuse(named, inserts.BROKEN, {picture.name})
        if not require_full and opts.cutouts and opts.graphics and not non_speech_unit and not finished_unit and flat_words:
            busy = [(float(c["start"]), float(c["end"])) for c in [*callouts, *visual_overlays]]
            busy += [(g.start, g.end) for g in graphics]
            taken: list[accents.Box] = [(0.0, 0.0, 1080.0, float(layouts.picture(layout)[0])),
                                        (0.0, float(sum(layouts.picture(layout))), 1080.0, 1920.0)]
            if opts.credit_text:
                taken.append(screen_plan.CREDIT_BOX)
            if burned.band_y:
                taken.append((0.0, burned.band_y[0] * 1920 - 20, 1080.0, burned.band_y[1] * 1920 + 20))
            if hook_drawn:
                geo = cards.layout_of(screen.hook)
                taken.append((0.0, geo["top"] - 20.0, 1080.0, geo["bottom"] + 20.0))
            shown_card = drawn_card(unit_for_ass)
            if shown_card:
                busy.append(shown_card)
            top, low = speech_captions.span(screen.captions, screen.shots) if screen.shots else (1536.0, 1536.0)
            try:
                more, left_out = accents.graphics_for_clip(
                    flat_words, float(unit["duration"]), media=media, pieces=pieces, trajectories=trajs,
                    src_w=src_w, src_h=src_h, bottom=top, under=low, taken=taken, busy_times=busy,
                )
                graphics = sorted([*graphics, *more], key=lambda g: g.start)
                graphics_left_out += left_out
            except Exception as err:  # noqa: BLE001 - as above
                graphics_left_out.append(f"not planned: {type(err).__name__}: {err}"[:200])
        sfx_cues = []
        if opts.sfx and not music_unit and not finished_unit:
            all_zooms = ([], []) if non_speech_unit else accents.zoom_times(trajs, pieces, segs)
            # what an insert hides is no event (HS6)
            zooms_in, zooms_out = ([t for t in ts if not inserts.hidden(t, graphics)] for ts in all_zooms)
            sfx_cues = retention_mod.plan_sfx_cues(
                float(unit["duration"]),
                hook_at=float(unit_for_ass["hook_overlay"]["start"]) if hook_drawn else None,
                punch_at=punch_at,
                zooms_in=zooms_in,
                zooms_out=zooms_out,
                graphics=[g.start for g in graphics] + [float(c["start"]) for c in callouts],
                cuts=[] if non_speech_unit else [
                    t for t in screen_plan.picture_cuts(trajs, pieces, float(unit["duration"]))
                    if not inserts.hidden(t, graphics) and all(abs(t - z) > 0.1 for z in [*all_zooms[0], *all_zooms[1]])],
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
            screen=screen,
            mask_swears=opts.mask_swears,
            keep_exact=(*opts.exact_texts(), *(unit.get("keep_exact_extra") or ())),
            lyric_keep_exact=() if music_unit else None,
        )
        ass_path.write_text(ass_text, encoding="utf-8")
        cap_dialogue_count = ass_mod.count_cap_dialogues(ass_text)

        originality: list[str] = list(unit.get("layer_types", []))
        if not hook_drawn:  # our hook counts as a layer only when the picture shows it
            originality = [t for t in originality if t != orig.HOOK]
        sfx_broken = retention_mod.broken_sfx() if opts.sfx and not music_unit and not finished_unit else []
        vo = unit.get("vo")
        voice_wav = Path(vo["wav"]) if vo and Path(vo["wav"]).exists() else None
        if vo and voice_wav is None:
            originality = [t for t in originality if t != "vo"]

        out_path = out_dir / f"clip_{i:02d}.mp4"
        want_loop = bool(unit.get("loop"))
        loop_built = want_loop
        loop_fade = want_loop and _fade_is_clean(pieces, trajs, float(unit["duration"]))
        kwargs = dict(
            lufs=ctx.settings.lufs_target, true_peak=ctx.settings.true_peak_db, src_w=src_w, src_h=src_h,
            voice_wav=voice_wav, voice_start=(vo or {}).get("start_s", 0.0), voice_s=(vo or {}).get("duration_s", 0.0),
            visual_overlays=visual_overlays or None,
            sfx_cues=sfx_cues or None,
            spoken=[(w["start"], w["end"]) for w in flat_words],
            graphics=graphics or None,
            loop_fade=loop_fade,
            stickers=stickers or None,
            source_fps=source_fps,
            max_fps=opts.output_fps_cap,
            preserve_source_fps=bool(opts.preserve_source_fps or opts.music_video),
            x264_crf=opts.x264_crf,
            music_beat_plan=unit.get("music_beat_plan"),
            **({"require_full": True} if require_full else {}),
            **({"keep_ranges": keep_ranges, "shot_cuts": shot_cuts} if has_cuts else {}),
        )
        cut_plan = unit.get("cut_plan") if len(segs) == 1 and not has_cuts else None
        drop = [tuple(x) for x in (cut_plan or {}).get("drop") or []]
        accents_failed = None
        planned_cuts = (drop, cut_plan)
        while True:
            try:
                try:
                    loud = render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                                loop_clip=want_loop, drop=drop or None, **kwargs)
                except RuntimeError as err:
                    if not drop or isinstance(err, ffmpeg_bin.Stuck):
                        raise
                    # The frame-removal filter failed on this build of ffmpeg: ship the clip with its source cuts, flagged.
                    drop = []
                    cut_plan = {**(cut_plan or {}), "applied": False}
                    loud = render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                                loop_clip=want_loop, **kwargs)
            except RuntimeError as err:
                if sfx_cues or graphics or stickers:
                    # Never lose a clip to an effect or a picture (HS8): once more without them, and the record says so.
                    accents_failed = str(err)[-200:]
                    sfx_cues, graphics, stickers = [], [], []
                    named = inserts.refuse(named, inserts.BROKEN)
                    drop, cut_plan = planned_cuts
                    kwargs.update(sfx_cues=None, graphics=None, stickers=None)
                    continue
                if not want_loop or isinstance(err, ffmpeg_bin.Stuck):
                    raise StageError(f"Clip {i}: {err}") from err
                # The loop cross-fade failed on this build of ffmpeg: ship the clip without it, honestly flagged.
                loop_built = False
                try:
                    loud = render_unit(media, out_path, segs, trajs, ass_path if captions_ok else None, ass_mod.FONTS_DIR,
                                loop_clip=False, **kwargs)
                except RuntimeError as err2:
                    raise StageError(str(err2)) from err2
            break
        # Only what the file holds is a layer.
        loud = dict(loud or {})
        sfx_cues, sfx_left_out = loud.pop("effects", []), loud.pop("effects_left_out", [])
        if not sfx_cues:
            originality = [t for t in originality if t != orig.SFX]
        if graphics and not opts.info_card:
            originality = sorted({*originality, orig.GRAPHIC})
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
        if no_card_reason or (
            not originality
            and not unit.get("headline_missing")
            and (not non_speech_unit or unit.get("text_from_frames"))
        ):
            exclude_reason = exclude_reason or no_card_reason or "originality_gate"
        if unit.get("needs_graphic") and orig.GRAPHIC not in originality:
            exclude_reason = exclude_reason or "originality_two_layer_share"
        if loud and loud.get("ok") is False:          # HS6: the file stays for a look, but nobody posts it
            exclude_reason = exclude_reason or "loudness_off_target"
        captions_burned = bool(captions_ok)
        muted_pass = unit.get("muted_pass")
        if muted_pass and not (captions_burned or burned.has_burned_captions):
            muted_pass = False  # captions (ours or source-burned) carry the hook with sound off
        layers = [l for l in unit.get("layers", []) if not (l["type"] == "vo" and voice_wav is None)]
        if not hook_drawn:
            layers = [{**l, "adds_info": False} if l["type"] == "text_info" else l for l in layers]
        if orig.GRAPHIC in originality:
            layers.append({"type": orig.GRAPHIC, "start_s": graphics[0].start, "end_s": graphics[-1].end, "adds_info": True})
        cut_s = max((float((t.get("meta") or {}).get("face_cut_s") or 0.0) for t in trajs), default=0.0)
        metas = [t.get("meta") or {} for t in trajs]
        offsets = [sum(float(m.get("length_s") or 0.0) for m in metas[:i]) for i in range(len(metas))]
        short_turns = [{**t, "start": round(t["start"] + at, 3), "end": round(t["end"] + at, 3)}
                       for m, at in zip(metas, offsets) for t in m.get("short_turns") or []]
        marks = [{"box": same[0]["box"], **{k: round(sum(m[k] for m in same), 2) for k in ("outside_s", "whole_s", "cut_s")}}
                 for same in zip(*(m.get("marks") or [] for m in metas))]          # HS19, over all segments
        whole = [tiles.is_whole(f, src_h) for t in trajs for f in t.get("frames") or []]
        whole_share = 0.0 if opts.music_video or not whole else sum(whole) / len(whole)
        accents_record = {
            "layout": layout,
            **({"whole_share": round(whole_share, 3)} if whole_share else {}),
            **({"spoken_hook": unit["spoken_hook"]} if unit.get("spoken_hook") else {}),
            "loudness": loud,
            **({"headline": unit.get("headline")} if "headline" in unit else {}),
            **({"headline_missing": True} if unit.get("headline_missing") else {}),
            **({"headline_checked": unit["headline_checked"], "headline_person": unit.get("headline_person") or ""}
               if unit.get("headline_checked") else {}),
            **({"about": unit["about"]} if unit.get("about") else {}),
            **({"campaign_check": unit["campaign_check"]} if unit.get("campaign_check") else {}),
            **({"loop_end": "fade" if loop_fade and loop_built else "hard cut"} if want_loop else {}),
            "caption_look": screen.look.name,
            "captions_on_mouth_s": screen.on_mouth_s,
            "captions_on_eyes_s": screen.on_eyes_s,
            "captions_on_chin_s": screen.on_chin_s,
            "positions": screen_plan.boxes(screen, bool(opts.credit_text and captions_ok), float(unit["duration"])),
            **({"emoji_left_out": emoji_left_out} if emoji_left_out else {}),
            **({"hook_faces": hook_faces} if hook_faces else {}),
            **({"face_cut_s": cut_s} if any((t.get("meta") or {}).get("face_cut_s") is not None for t in trajs) else {}),
            **({"short_turns": short_turns} if short_turns else {}),
            **({"marks": marks} if marks else {}),
            "sfx_cue_count": len(sfx_cues),
            **({"sfx_cues": [{"name": c.name, "time_s": c.time_s, "gain_db": c.gain_db, "below_speech_db": c.below_speech_db}
                              for c in sfx_cues]} if sfx_cues else {}),
            **({"sfx_left_out": [*sfx_left_out, *sfx_broken]} if (sfx_left_out or sfx_broken) else {}),
            "graphic_count": len(graphics),
            **({"graphics": [g.to_json() for g in graphics]} if graphics else {}),
            "pictures_said": [n.to_json() for n in named],
            **({"graphics_left_out": graphics_left_out} if graphics_left_out else {}),
            **({"accents_failed": accents_failed} if accents_failed else {}),
        }
        # the posting side counts the layers of this list
        if orig.SFX in originality:
            layers.append({"type": orig.SFX, "start_s": sfx_cues[0].time_s, "end_s": sfx_cues[-1].time_s, "adds_info": True})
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
            **accents_record,
            "qc": qc_res.to_json(),
            "phash": h["phash"] if h else None,
            "nearest_posted_hash_distance": nearest,
            "judge": {
                "originality_pass": (bool(originality) or non_speech_unit or bool(unit.get("headline_missing"))) and exclude_reason is None,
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
        evidence = write_render_evidence(
            out_path, {**evidence, "excluded": exclude_reason is not None}, sha256=file_sha256(out_path)
        )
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
            **accents_record,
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
        from ..edits import auto_replay

        entry["edit_source"] = str(auto_replay.save_source(
            out_path, entry, ass_text if captions_ok else "", trajs,
            {**kwargs, "drop": drop or None, "loop_clip": loop_built},
            captions=screen_plan.flat_words(seg_words_for_ass, segs), shots=screen.shots,
            hook=unit_for_ass["hook_overlay"] if hook_drawn else None, effects=sfx_cues,
            generated=made_files,
        ))
        (excluded if exclude_reason else outputs).append(entry)
        if not exclude_reason:
            pictures_used += [inserts.file_of(g) for g in graphics if inserts.is_insert(g)]

    if not outputs:
        why = ", ".join(sorted({str(e["exclude_reason"]) for e in excluded}
                               | {r["reasons"][0] for r in render_rejected.values()}))
        message = "No clip passed the profile rules." if render_rejected else "No clips were rendered that passed the autoclip profile."
        raise StageError(message + (f" Left out: {why.rstrip('.')}." if why else ""))
    return {
        "profile": "autoclip",
        "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
        "outputs": outputs + excluded,
        "excluded": [e["clip"] for e in excluded],
        "rejected": {**plan.get("rejected", {}), **render_rejected, **{
            str(i): {"reasons": ["duplicate_moment"], "duplicate_of": stays, "start": plan["units"][str(i)]["start"],
                     "end": plan["units"][str(i)]["end"], "at": "render"} for i, stays in twins.items()}},
        "originality_share": plan.get("originality_share"),
        "two_layer_share": plan.get("two_layer_share"),
        "emoji_ok": emoji_ok,
        "captions_burned": captions_ok,
        "caption_preset": ctx.settings.caption_preset,
        "camera_settings": ctx.settings.camera.__dict__.copy(),
        "trajectories": camera["trajectories"],
        **({"mode": plan["mode"]} if plan.get("mode") in ("music", "action") else {}),
    }
