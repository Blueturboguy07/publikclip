"""Finished vertical edits: footage the campaign hands out as ready-made 9:16 videos.

Such a source already has its own framing, captions and pace. The normal path would zoom into it,
print a second set of captions over the first and cut it short. With `finished_edit` on, the
whole file is one clip: full frame, untouched sound, no captions, callouts, stills, progress bar or
effects of ours. Added is only our own headline (with `info_card` on a short hook and one information card after it),
placed where the picture has the least text and detail.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np

ASPECT = 9.0 / 16.0
ASPECT_TOLERANCE = 0.02
HOOK_S = 2.6
CARD_GAP_S = 0.3
CARD_S = 4.0
# Centre heights on the 1920 canvas, best first. Lower than 1330 sits under the apps' own buttons.
SPOTS = (320, 1330, 1080, 560)
BAND_HALF = 130
# A later spot must be clearly calmer than an earlier one to win.
SPOT_MARGIN = 0.6


def applies(opts, probe: dict | None) -> bool:
    """True for a source that is already 9:16 and short enough to be used whole."""
    probe = probe or {}
    w, h = float(probe.get("width") or 0), float(probe.get("height") or 0)
    dur = float(probe.get("duration_sec") or 0.0)
    if not getattr(opts, "finished_edit", False) or w <= 0 or h <= 0 or dur <= 0:
        return False
    return abs(w / h - ASPECT) <= ASPECT_TOLERANCE and dur <= float(opts.max_length_s) + 0.5


def footage_name(media: str) -> str:
    """The words of the file name, without the downloader's prefix: the only label such footage has."""
    stem = re.sub(r"^bloxclips_[0-9a-f]{6,}_", "", Path(media).stem)
    stem = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stem)
    return re.sub(r"[_\s]+", " ", stem).strip()


def card_style(style: str, text: str, pool: list[str]) -> str:
    """The big outlined headline look covers a face with more than a few words: such a card gets a boxed look."""
    if style != "headline" or len(text.split()) <= 6:
        return style
    return next((s for s in pool if s != "headline"), "banner")


def windows(duration: float) -> tuple[tuple[float, float], tuple[float, float]]:
    """(hook, card) times. The card follows the hook, so both are really seen."""
    hook = (0.0, round(min(HOOK_S, duration / 3.0), 2))
    start = hook[1] + CARD_GAP_S
    return hook, (round(start, 2), round(min(start + CARD_S, duration - 0.2), 2))


def jpegs(frames: list[np.ndarray], width: int = 540) -> list[bytes]:
    import cv2

    out = []
    for frame in frames:
        h, w = frame.shape[:2]
        ok, buf = cv2.imencode(".jpg", cv2.resize(frame, (width, int(h * width / w))), [cv2.IMWRITE_JPEG_QUALITY, 82])
        if ok:
            out.append(buf.tobytes())
    return out


_FRAMES_NOTE = (
    "\n\nThis video is a finished edit from the campaign's own footage folder, posted as it is. The attached images are "
    "frames of it in time order. For this video the text and the characters you can clearly read or see in the frames are "
    "also allowed facts, next to the title and the brief. Follow every rule in the brief for on-screen text. "
    "The video already shows its own title or captions: the hook_variants must not repeat or paraphrase any text printed in "
    "the frames, they must add something to it. {context} Never claim a record, a first, a biggest, a best, a rarity "
    "or a result unless a frame or the brief says exactly that. Set violates_brief to true if anything in the frames breaks "
    "a rule of the brief."
)


_ACTION_NOTE = (
    "\n\nThis clip has no speech. The attached images are frames of it in time order. What you can clearly read or see in "
    "them is also an allowed fact, next to the title and the brief. The hook_variants must fit exactly what happens in "
    "these frames, in the language of that subject: no gaming words for a sport, no sport words for a game. "
    "{context} Name the person or game the campaign is about there or in the hook, and "
    "state things plainly without saying where you read them. Never claim a record, a "
    "first, a biggest, a best, a rarity, a reaction or a result unless a frame or the brief says exactly that. Set "
    "violates_brief to true if the frames break a rule of the brief, if the person or game the brief is about cannot be "
    "seen in them, or if nothing worth watching happens."
)


FRAMES_NOTE = _FRAMES_NOTE.format(context=(
    "The context_card appears right after the hook, 3 to 14 words, and tells a "
    "new viewer what game this is, who the character is or what is going on: only what the frames show or the clip says, "
    "plus names from the title or the brief. card_proof is the text or the thing in the frames, or the exact words of the "
    "clip, that carries it."))
ACTION_NOTE = _ACTION_NOTE.format(context=(
    "The context_card, 3 to 14 words, tells a new viewer who this is, which game or event it is or what is going on: only what "
    "the frames show, plus names from the title or the brief. card_proof is the text or the thing in the frames that carries it."))
_HEADLINE_NOTE = (
    "The headline says what happens in the frames; basis is then the text or the thing in the frames that carries it, in your "
    "own words, and who is the person, character or game you can see or the title or the brief names. Look at all frames first "
    "and take the most striking event of the whole clip, the strangest thing that is done, not the first one: 'uses giant red "
    "mushrooms as stepping stones' is good, 'runs past wooden doors' is flat. One single event may be told when it is clearly seen "
    "in at least one frame, but never as if it went on all the time. A place, a ground or a state that only some of the frames "
    "show is not given for the whole clip. "
)


WRITE_NOTE = (
    "\n\nThe attached images are frames of this clip in time order. What you can clearly read or see in them is also an allowed "
    "fact, next to the title and the brief. Do not repeat text that is printed in the frames. " + _HEADLINE_NOTE
)


def note(action: bool, info_card: bool) -> str:
    """What the plan call is told about the attached frames."""
    if info_card:
        return ACTION_NOTE if action else FRAMES_NOTE
    return (_ACTION_NOTE if action else _FRAMES_NOTE).format(context=_HEADLINE_NOTE)


def busyness(frames: list[np.ndarray], center_y: int) -> float:
    """Share of strong edges in the band around `center_y` (text gives many), the worst frame counts."""
    import cv2

    worst = 0.0
    for frame in frames:
        grey = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (540, 960))
        band = grey[max(0, (center_y - BAND_HALF) // 2) : (center_y + BAND_HALF) // 2, 40:500]
        worst = max(worst, float((cv2.Canny(band, 100, 220) > 0).mean()))
    return worst


def pick_spot(frames: list[np.ndarray]) -> int:
    best, best_v = SPOTS[0], None
    for spot in SPOTS:
        v = busyness(frames, spot) if frames else 0.0
        if best_v is None or v < best_v * SPOT_MARGIN:
            best, best_v = spot, v
    return best


def sample_frames(media: str, start: float, end: float, count: int = 5) -> list[np.ndarray]:
    import cv2

    cap = cv2.VideoCapture(str(media))
    out: list[np.ndarray] = []
    try:
        for k in range(count):
            cap.set(cv2.CAP_PROP_POS_MSEC, 1000.0 * (start + (end - start) * (k + 0.5) / count))
            ok, frame = cap.read()
            if ok:
                out.append(frame)
    finally:
        cap.release()
    return out


def full_frame_trajectory(duration: float, src_w: int, src_h: int, fps: int, cuts: list[int]) -> dict:
    """A still camera on the whole picture (trimmed to exact 9:16 when it is a few pixels off)."""
    w = min(float(src_w), src_h * ASPECT)
    h = w / ASPECT
    frame = [round((src_w - w) / 2, 2), round((src_h - h) / 2, 2), round(w, 2), round(h, 2)]
    n = max(1, int(round(duration * fps)))
    return {
        "fps": fps, "frames": [list(frame) for _ in range(n)], "cuts": [c for c in cuts if 0 < c < n],
        "punches": [], "union_locked": [],
        "meta": {"tracks": 0, "speakers_canonical": {}, "switch_cuts": 0, "shot_cuts": len(cuts), "finished_edit": True},
    }
