"""What stands where on the screen of a clip: the layout, the headline, the captions and the pictures (docs/INVARIANTS.md,
HS7, HS9, HS12, HS15).

One function decides it twice: the camera stage asks which layout a clip needs, because the crop depends on it, and the
render asks for the final places. Both give it the same words and the same trajectories, so both get the same answer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..camera import layouts
from ..captions import ass as ass_mod
from . import accents, cards, hook_place, inserts, places, speech_captions
from .options import AutoclipOptions

CREDIT_BOX = (0.0, 1480.0, float(places.RIGHT), 1536.0)


@dataclass(frozen=True)
class Screen:
    layout: str
    look: ass_mod.Preset
    hook: dict | None = None                                  # the headline overlay with its place
    hook_faces: dict | None = None
    captions: list[speech_captions.Caption] = field(default_factory=list)
    shots: list[speech_captions.Shot] = field(default_factory=list)
    pictures: list[accents.Graphic] = field(default_factory=list)   # the inserts
    on_mouth_s: float = 0.0
    on_eyes_s: float = 0.0
    on_chin_s: float = 0.0
    named: list[inserts.Named] = field(default_factory=list)  # every named thing, shown or refused


def flat_words(seg_words: Sequence[Sequence[ass_mod.Word]], segments: Sequence[dict]) -> list[dict]:
    """The spoken words on the clock of the finished clip, with who says them and in which segment."""
    out, offset = [], 0.0
    for part, (words, seg) in enumerate(zip(seg_words, segments)):
        for w in words:
            text = ass_mod.strip_asr_noise(str(w.text))
            if text:
                out.append({"text": text, "start": float(w.start) + offset, "end": float(w.end) + offset,
                            "emphasized": bool(w.emphasized), "speaker": getattr(w, "speaker", None), "part": part})
        offset += max(0.0, float(seg["end"]) - float(seg["start"]))
    out.sort(key=lambda d: (d["start"], d["end"]))
    return out


def picture_cuts(trajectories: Sequence[dict], pieces: Sequence[accents.Piece], total: float) -> list[float]:
    """When the picture of the finished clip cuts: the cuts of the source, those of the crop, and the joins of segments."""
    out = {round(p.out_a, 4) for before, p in zip(pieces, pieces[1:]) if p.part != before.part}
    for part, traj in enumerate(trajectories):
        fps, start = float(traj.get("fps", 25)), float(traj["clip_start"])
        exact = [float(t) for t in (traj.get("meta") or {}).get("picture_cuts") or []]
        frames = [c / fps for c in traj.get("cuts") or []]
        for t in [*exact, *(f for f in frames if all(abs(f - e) > 1.5 / fps for e in exact))]:
            at = accents.to_clip(pieces, start + t, part)
            if at is not None:
                out.add(round(at, 4))
    return sorted(t for t in out if 0.0 < t < total)


def arrange(
    unit: dict, words: Sequence[dict], trajectories: Sequence[dict], pieces: Sequence[accents.Piece], opts: AutoclipOptions, *,
    hook: dict | None, captions: bool, burned: accents.Box | None = None, layout: str = layouts.FULL, last_resort: bool = False,
    punch_at: float | None = None, used: Sequence[str] = (),
) -> Screen | None:
    """Everything that is drawn over a clip in this layout, or None when the clip needs another layout: full and tall are only
    for a clip whose headline and captions have a place clear of the faces there.
    `words` from `flat_words`; `hook`: the headline overlay, if one is drawn; `captions`: whether the words are shown;
    `burned`: the band of the captions that the source itself has. `punch_at`: where the punch line starts;
    `used`: the pictures that earlier clips of the source showed. `last_resort`: the best that this layout allows, never
    None (a crop that was made for it is all there is)."""
    total = float(unit["duration"])
    bands = layout == layouts.BANDS
    finished = bool(unit.get("finished_edit"))
    speech = unit.get("mode") not in ("music", "action") and not finished
    fps = float(trajectories[0].get("fps", 25))
    faces = accents.faces_by_frame(pieces, trajectories, 0.0, total)                       # all of them, for the captions
    counting = accents.faces_by_frame(pieces, trajectories, 0.0, total, counting=True)     # for headline and pictures
    look = speech_captions.look_of(unit.get("caption_preset"), opts.caption_pinned)
    shown = _captions(unit, words, opts) if captions else []
    cuts = picture_cuts(trajectories, pieces, total)
    fixed = [CREDIT_BOX] if opts.credit_text else []
    pictured = (trajectories[0].get("meta") or {}).get("whole_picture")    # a layout wish: the texts go around the picture
    picture = (0.0, float(pictured[0]), 1080.0, float(pictured[1])) if pictured else None

    def rows(above: float = 0.0) -> list[speech_captions.Shot] | None:
        """The heights of the captions, all below `above`."""
        if not shown:
            return []
        taken = [*fixed, *([(0.0, 0.0, 1080.0, above)] if above > 0 else [])]
        if picture is not None:     # below the whole picture, if their strip (HS15 d) has room there
            # first with the usual distance to it, then touching it, then with the one pixel that rounding takes
            for closer in (0.0, float(speech_captions.CLEAR), speech_captions.CLEAR + 1.0):
                around = [*taken, (0.0, picture[1] + closer, 1080.0, picture[3] - closer), *([burned] if burned is not None else [])]
                got = speech_captions.place(shown, cuts, total, faces, fps, layout, look, around)
                if got is not None:
                    return got
        if burned is not None:      # not over the text of the source, if there is a choice
            got = speech_captions.place(shown, cuts, total, faces, fps, layout, look, [*taken, burned])
            if got is not None and not any(s.level > 2 for s in got):
                return got
        return speech_captions.place(shown, cuts, total, faces, fps, layout, look, taken, last_resort)

    shots = rows()
    if shots is None:
        return None
    placed, record = None, None
    if hook is not None:
        whole = counting or []
        end = min(float(hook["end"]), total)
        if end < total - 0.05:                                  # the old short hook, with `info_card`
            whole = whole[int(float(hook["start"]) * fps) : int(end * fps) + 1]
        top = speech_captions.span(shown, shots)[0] if shots else hook_place.TEXT_BOTTOM
        taken = [*fixed, *([burned] if burned is not None else [])]
        if bands:
            spot = hook_place.place_on_top(hook, whole, top, taken)
        elif picture is not None:
            spot = _around_picture(hook, whole, picture, top, taken)
            if spot is None:
                if not last_resort:
                    return None
                spot = hook_place.place_on_top(hook, whole, top, taken)
        elif speech and not opts.info_card:
            known: dict[float, bool] = {}

            def captions_fit(boxes: list[accents.Box]) -> bool:
                low = max(b[3] for b in boxes)
                if low + speech_captions.CLEAR <= speech_captions.WIDE_TOP:
                    return True
                if low not in known:
                    known[low] = rows(low) is not None
                return known[low]

            spot = hook_place.clear_place(hook, whole, taken, captions_fit)
            if spot is None and burned is not None:             # decided without it by the camera stage
                spot = hook_place.clear_place(hook, whole, fixed, captions_fit)
            if spot is None:
                if not last_resort:
                    return None
                spot = hook_place.place_on_top(hook, whole, top, taken)
        elif opts.music_video:
            # Music videos on TikTok/Reels keep hooks in the upper safe zone so platform bottom UI never covers them.
            spot = hook_place.place_hook(hook, whole, top, taken, lower=False)
        else:
            spot = hook_place.place_hook(hook, whole, top, taken)
        placed = hook_place.with_place(hook, spot)
        if (picture is not None or (speech and not bands and not opts.info_card)) and shown:
            shots = rows(max(b[3] for b in hook_place.boxes_of(placed)))
            if shots is None:
                return None
        share, eyes = hook_place.on_face(placed, whole)
        record = {"place": spot.why, "on_face_share": share, "on_eyes": eyes} if faces is not None else {"place": spot.why}
    named = _named(unit, words, opts, hook, shown, cuts, punch_at, used)
    if burned is not None and not shown:
        named = inserts.refuse(named, inserts.OWN_CAPTIONS)
    return Screen(layout, look, placed, record, shown, shots, inserts.pictures(named),
                  *(speech_captions.on_part_s(part, shown, shots, faces, fps, layout)
                    for part in (speech_captions.mouth, speech_captions.eyes, speech_captions.chin)), named)


def _around_picture(hook: dict, faces: Sequence, picture: accents.Box, bottom: float,
                    taken: Sequence[accents.Box]) -> hook_place.Placed | None:
    """The headline above the whole picture; where there is no room for it, a place clear of the faces; else None."""
    spot = hook_place.place_hook(hook, faces, picture[1], taken, lower=False)
    low = max(b[3] for b in hook_place.boxes_of(hook_place.with_place(hook, spot)))
    if spot.why != "least_overlap" and low <= picture[1]:
        return spot
    spot = hook_place.place_hook(hook, faces, bottom, taken)
    return None if spot.why == "least_overlap" else spot


def _named(unit: dict, words: Sequence[dict], opts: AutoclipOptions, hook: dict | None, shown: Sequence[speech_captions.Caption],
           cuts: Sequence[float], punch_at: float | None, used: Sequence[str]) -> list[inserts.Named]:
    """The named things of a clip that may have inserts, with those that it has."""
    if not opts.graphics or opts.info_card or unit.get("finished_edit") or unit.get("mode") in ("music", "action") or not words:
        return []
    total = float(unit["duration"])
    proofs = unit.get("literal_visuals")
    return inserts.plan(words, total, str((hook or {}).get("text", "")), about=unit.get("about") or (), products=opts.product_names or (),
                        captions=shown, punch_at=punch_at, cuts=cuts, used=used,
                        full=opts.picture_layout == layouts.FULL, literal_visuals=proofs if isinstance(proofs, list) else (),
                        most=inserts.most_with_sound(total, hook is not None) if opts.sfx else None)     # each has its sound (HS7)


def boxes(screen: Screen, credit: bool, total: float) -> dict:
    """Every drawn element with its box in pixels, for the record, and those that break HS15. An insert is
    none of them: it stands in the place of the talk."""
    out = [{"what": "headline", "start_s": float(screen.hook["start"]), "end_s": min(total, float(screen.hook["end"])),
            "box": [round(v) for v in b]} for b in hook_place.boxes_of(screen.hook)] if screen.hook else []
    for n, s in enumerate(screen.shots):
        here = [speech_captions.box(c, y) for c in screen.captions for a, b, y in speech_captions.heights(c, [s]) if a < s.end and b > s.start]
        if here:
            out.append({"what": "captions", "start_s": round(s.start, 3), "end_s": round(s.end, 3), "level": s.level,
                        "box": [round(f(b[k] for b in here)) for k, f in enumerate((min, min, max, max))]})
    if credit:
        out.append({"what": "credit", "start_s": 0.0, "end_s": total, "box": [round(v) for v in CREDIT_BOX]})
    return {"boxes": out, "outside": [b["what"] for b in out if not places.inside(b["box"]) or b.get("level", 1) > 1]}


def _captions(unit: dict, words: Sequence[dict], opts: AutoclipOptions) -> list[speech_captions.Caption]:
    look = speech_captions.look_of(unit.get("caption_preset"), opts.caption_pinned)
    # Lyric captions in music mode always apply MW swear masking (never exempting lyrics via keep_exact)
    cap_keep = () if unit.get("mode") == "music" else opts.exact_texts()
    return speech_captions.chunk(
        words, look, float(unit["duration"]), colored=not opts.caption_pinned,
        mask_swears=opts.mask_swears, keep_exact=cap_keep,
    )


def emoji_files(hook: dict | None) -> tuple[list[tuple[Path, int, int, int]], list[str]]:
    """((file, x, y, size) of the emoji of a placed headline, those whose file cannot be drawn)."""
    from . import headline

    chars = list((hook or {}).get("emoji") or [])
    if not chars:
        return [], []
    out, broken = [], []
    for char, (x, y, s) in zip(chars, cards.layout_of(hook)["emoji"]):
        path = headline.emoji_file(char)
        if path is None or accents.cutout_file(Path(path).stem) is None:
            broken.append(char)
        else:
            out.append((Path(path), x, y, s))
    return out, broken


def full_picture_text_problem(screen: Screen, credit: str, captions_available: bool, total: float) -> str | None:
    """The full layout cannot fall back to a band when the text would cover a face."""
    if credit and not captions_available:
        return "Full-screen clip cannot draw the required credit."
    if screen.on_mouth_s or screen.on_eyes_s or screen.on_chin_s or (screen.hook_faces or {}).get("on_face_share"):
        return "Full-screen headline or captions would cover a face."
    drawn = boxes(screen, bool(credit), total)["boxes"]
    for i, element in enumerate(drawn):
        if not places.inside(element["box"]):
            return "Full-screen text would lie outside the visible area."
        if any(element["what"] != other["what"]
               and min(element["end_s"], other["end_s"]) > max(element["start_s"], other["start_s"])
               and hook_place.area(element["box"], other["box"]) > 0 for other in drawn[:i]):
            return "Full-screen headline, captions or credit would overlap."
    return None
