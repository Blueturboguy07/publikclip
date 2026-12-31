"""Headless visual & audio retention layers for vertical short-form clips.

Zero external downloads required — all kinetic callouts and retention progress
bars are pure libass vector drawings inside the clip's single .ass file, and
all micro-SFX are WAV files bundled in `publikclip_pipeline/audio_library/bundled_sfx/`
(sources and licences: SOURCES.md there).

Optional B-roll visual overlays from `edits/visuals.py` are strictly non-blocking
and only attached when pre-cached overlay files or an explicit Pexels API key +
visual plan are present; otherwise clips fall back cleanly to kinetic callouts.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
import subprocess
from typing import Any, Sequence

from ..captions import ass as ass_mod
from .. import mild_words
from ..captions.ass import PLAY_RES_X, PLAY_RES_Y, _esc, _fmt_time
from ..render import ffmpeg_bin
from .cards import _rounded_rect

BUNDLED_SFX_DIR = Path(__file__).resolve().parent.parent / "audio_library" / "bundled_sfx"

CALLOUT_Y = 1140
CALLOUT_MIN_START_S = 3.2
CALLOUT_MIN_GAP_S = 5.0
CALLOUT_DEFAULT_DUR_S = 2.0
PROGRESS_BAR_HEIGHT_PX = 8
SFX_GAIN_DB = -16.0          # only when the sound of the clip cannot be measured (accents.gains_for)
SFX_OF = {"hook": "whoosh_in", "punch": "ding", "zoom": "thump", "graphic": "pop", "cut": "cut_soft"}
SFX_NAMES = tuple(SFX_OF.values())
SFX_CLIP_S_PER_CUE = 3.0
SFX_MIN_GAP_S = 1.5
CUT_GAP_S = 4.0             # the sound of a cut keeps this far from every other effect

_STAT_TOKEN_RE = re.compile(
    r"^(?:[$€£¥]?\d[\d,\.]*(?:[%kKmMbBxX+]|x)?|\d+[\-/]\d+)$"
)
_NUMERIC_ANY_RE = re.compile(r"\d")
_CLEAN_EDGE_RE = re.compile(r"^[^A-Za-z0-9$€£¥%+\-]+|[^A-Za-z0-9%+\-xX]+$")

CALLOUT_POWER_WORDS = set(ass_mod.POWER_WORDS) | {
    "revenue", "growth", "viral", "mistake", "trap", "strategy", "distribution",
    "profit", "always", "exact", "rule", "hack", "clutch", "first", "biggest",
    "fastest", "wrong", "only", "real", "double", "triple", "broke", "rich",
    "winner", "losing", "scaled", "scale", "founder", "startup", "retention",
}

_STOP_NEIGHBORS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "at", "for",
    "with", "from", "by", "is", "are", "was", "were", "be", "been", "that",
    "this", "it", "i", "we", "you", "they", "he", "she", "so", "just", "like",
    "um", "uh", "very", "really",
}


@dataclass(frozen=True)
class SfxCue:
    name: str
    path: Path
    time_s: float
    gain_db: float = SFX_GAIN_DB
    below_speech_db: float | None = None   # its loudest 200 ms, under the speech around it


def _plays(path: Path) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    try:
        return _decodes(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, subprocess.SubprocessError):
        return False


@lru_cache(maxsize=256)
def _decodes(path: str, _mtime: int, _size: int) -> bool:
    """True, or an error: only a good reading is kept, a failed one must not reach the next clip (HS8)."""
    got = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-xerror", "-i", path, "-map", "0:a:0", "-ac", "1", "-f", "s16le", "-"],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
    )
    if got.returncode != 0 or not any(got.stdout):
        raise OSError(f"{path} cannot be played")
    return True


def sfx_path(name: str) -> Path | None:
    """A bundled sound effect that is there and can be played, else None: the clip is then made without it (HS8)."""
    fname = name if name.endswith(".wav") else f"{name}.wav"
    p = BUNDLED_SFX_DIR / fname
    return p if _plays(p) else None


def sfx_ready(*kinds: str) -> bool:
    """Can an effect be played for one of these moments (default: for any)?"""
    return any(sfx_path(SFX_OF[k]) is not None for k in kinds or SFX_OF)


def broken_sfx() -> list[str]:
    """The effects that are missing or cannot be played, for the record of the clip (HS8)."""
    return [name for name in SFX_NAMES if sfx_path(name) is None]


def _normalize_words(words: Sequence[Any], unit_plan: dict | None = None) -> list[dict]:
    """Accept flat `[Word | dict]` or per-segment `[[Word | dict], ...]` and return
    clip-timeline dicts `{'text', 'start', 'end', 'emphasized'}`."""
    if not words:
        return []
    first = words[0]
    is_nested = isinstance(first, (list, tuple))
    out: list[dict] = []
    if is_nested:
        segs = (unit_plan or {}).get("segments") or []
        offset = 0.0
        for idx, seg_ws in enumerate(words):
            for w in seg_ws or ():
                if isinstance(w, dict):
                    txt = str(w.get("word", w.get("text", ""))).strip()
                    s = float(w.get("start", 0.0)) + offset
                    e = float(w.get("end", s + 0.1)) + offset
                    emp = bool(w.get("emphasized", False))
                else:
                    txt = str(getattr(w, "text", "")).strip()
                    s = float(getattr(w, "start", 0.0)) + offset
                    e = float(getattr(w, "end", s + 0.1)) + offset
                    emp = bool(getattr(w, "emphasized", False))
                txt = ass_mod.strip_asr_noise(txt)
                if txt:
                    out.append({"text": txt, "start": s, "end": e, "emphasized": emp})
            if idx < len(segs):
                offset += max(0.0, float(segs[idx]["end"]) - float(segs[idx]["start"]))
    else:
        for w in words:
            if isinstance(w, dict):
                txt = str(w.get("word", w.get("text", ""))).strip()
                s = float(w.get("start", 0.0))
                e = float(w.get("end", s + 0.1))
                emp = bool(w.get("emphasized", False))
            else:
                txt = str(getattr(w, "text", "")).strip()
                s = float(getattr(w, "start", 0.0))
                e = float(getattr(w, "end", s + 0.1))
                emp = bool(getattr(w, "emphasized", False))
            txt = ass_mod.strip_asr_noise(txt)
            if txt:
                out.append({"text": txt, "start": s, "end": e, "emphasized": emp})
    out.sort(key=lambda d: (d["start"], d["end"]))
    return out


def _clean_token(tok: str) -> str:
    return _CLEAN_EDGE_RE.sub("", tok).strip()


def _build_phrase(flat: list[dict], idx: int, kind: str) -> str:
    """Build a crisp 1-3 word callout badge phrase anchored at word `idx`."""
    cur = _clean_token(flat[idx]["text"])
    tokens = [cur]
    if kind == "stat" and idx + 1 < len(flat):
        nxt = _clean_token(flat[idx + 1]["text"])
        if nxt and nxt.lower() not in _STOP_NEIGHBORS and len(cur) + 1 + len(nxt) <= 20:
            tokens.append(nxt)
    elif kind != "stat":
        if idx + 1 < len(flat):
            nxt = _clean_token(flat[idx + 1]["text"])
            if nxt and nxt.lower() not in _STOP_NEIGHBORS and len(cur) + 1 + len(nxt) <= 20:
                tokens.append(nxt)
        if len(tokens) == 1 and idx > 0:
            prev = _clean_token(flat[idx - 1]["text"])
            if prev and prev.lower() not in _STOP_NEIGHBORS and len(prev) + 1 + len(cur) <= 20:
                tokens.insert(0, prev)
    phrase = " ".join(t for t in tokens if t).upper()
    if len(phrase) > 22:
        phrase = cur.upper()[:22]
    return phrase


def extract_keyword_callouts(
    words: Sequence[Any],
    unit_plan: dict | None,
    clip_duration: float,
    max_callouts: int = 3,
) -> list[dict]:
    """Generate 1-3 crisp mid-clip kinetic stat/power-phrase badge events.

    Rules:
      - Start `t >= 3.2s` (and after the opening hook and the context card that follows it).
      - Spaced `>= 5.0s` apart.
      - Placed at `y = 1140` (safe lower-middle: below split-screen top facecams and above `margin_v = 500` subtitles at `y ~ 1340-1420`).
      - Never overlaps the headline or card window: with a headline for the whole clip there is none (HS2).
    """
    dur = float(clip_duration or 0.0)
    budget = max(0, int(max_callouts))
    if budget == 0 or dur < CALLOUT_MIN_START_S + 1.2:
        return []

    flat = _normalize_words(words, unit_plan)
    if not flat:
        return []

    min_start = CALLOUT_MIN_START_S
    if unit_plan:
        for key in ("hook_overlay", "card"):
            item = unit_plan.get(key)
            if isinstance(item, dict) and item.get("end") is not None:
                try:
                    min_start = max(min_start, float(item["end"]) + 0.35)
                except (TypeError, ValueError):
                    pass
    max_start = dur - 1.1
    if max_start <= min_start:
        return []

    candidates: list[tuple[float, float, int, str, str]] = []
    for idx, w in enumerate(flat):
        t = float(w["start"])
        if t < min_start or t > max_start:
            continue
        tok = _clean_token(w["text"])
        if len(tok) < 2:
            continue
        low = tok.lower()
        score = 0.0
        kind = "emphasis"
        if _STAT_TOKEN_RE.match(tok) or _NUMERIC_ANY_RE.search(tok):
            score = 10.0 + (1.5 if w["emphasized"] else 0.0)
            kind = "stat"
        elif low in CALLOUT_POWER_WORDS:
            score = 7.5 + (1.5 if w["emphasized"] else 0.0)
            kind = "power"
        elif w["emphasized"] and low not in _STOP_NEIGHBORS and len(tok) >= 4:
            score = 5.0
            kind = "emphasis"
        elif low not in _STOP_NEIGHBORS and len(tok) >= 6:
            score = 2.0
            kind = "keyword"
        else:
            continue
        phrase = _build_phrase(flat, idx, kind)
        if not phrase or len(phrase) < 2:
            continue
        candidates.append((score, t, idx, kind, phrase))

    if not candidates:
        return []

    candidates.sort(key=lambda c: (-c[0], c[1]))
    chosen: list[dict] = []
    seen_phrases: set[str] = set()
    for score, t, _idx, kind, phrase in candidates:
        if len(chosen) >= budget:
            break
        if phrase in seen_phrases:
            continue
        if any(abs(t - c["start"]) < CALLOUT_MIN_GAP_S for c in chosen):
            continue
        end = min(dur - 0.35, t + CALLOUT_DEFAULT_DUR_S)
        if end - t < 0.8:
            continue
        chosen.append(
            {
                "text": phrase,
                "start": round(t, 3),
                "end": round(end, 3),
                "y": CALLOUT_Y,
                "kind": kind,
                "score": round(score, 2),
            }
        )
        seen_phrases.add(phrase)

    chosen.sort(key=lambda c: c["start"])
    return chosen


def callout_style_lines() -> list[str]:
    """ASS [V4+ Styles] definitions for kinetic mid-clip callout pill badges."""
    return [
        (
            "Style: CalloutBox,Archivo Black,46,&H00121218,&H00121218,&H0000E5FF,&H00000000,"
            "0,0,0,0,100,100,0,0,1,3,0,5,0,0,0,1\n"
        ),
        (
            "Style: CalloutText,Archivo Black,44,&H0000E5FF,&H0000E5FF,&H00000000,&H00000000,"
            "-1,0,0,0,100,100,0,0,1,4,2,5,40,40,0,1\n"
        ),
    ]


def callout_dialogues(
    callouts: Sequence[dict], *,
    mask: bool = True, mask_swears: bool = True, keep_exact: Sequence[str] = (),
) -> list[str]:
    """Render kinetic callouts as pure ASS vector pill + bold pop animation at y ≈ 1140."""
    lines: list[str] = []
    cx = PLAY_RES_X // 2
    for item in callouts:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        if mask:
            text = mild_words.mask_text(text, mask_swears=mask_swears, keep_exact=keep_exact)
        start = float(item["start"])
        end = float(item["end"])
        if end <= start:
            continue
        cy = int(item.get("y", CALLOUT_Y))
        est_w = max(240, min(820, int(len(text) * 44 * 0.62) + 84))
        est_h = 84
        radius = min(28, est_h // 2)
        path = _rounded_rect(est_w, est_h, radius)
        pop_anim = (
            "\\fscx72\\fscy72"
            "\\t(0,110,\\fscx105\\fscy105)"
            "\\t(110,190,\\fscx100\\fscy100)"
            "\\fad(70,130)"
        )
        t_a, t_b = _fmt_time(start), _fmt_time(end)
        lines.append(
            f"Dialogue: 3,{t_a},{t_b},CalloutBox,,0,0,0,"
            f"{{\\an5\\pos({cx},{cy})\\1a&H18&\\3c&H00E5FF&\\bord3{pop_anim}\\p1}}{path}{{\\p0}}\n"
        )
        lines.append(
            f"Dialogue: 4,{t_a},{t_b},CalloutText,,0,0,0,"
            f"{{\\an5\\pos({cx},{cy}){pop_anim}}}{_esc(text)}\n"
        )
    return lines


def progress_bar_style_lines(color: str = "&H0000E5FF") -> list[str]:
    """ASS [V4+ Styles] definition for the animated 8px retention progress bar."""
    return [
        (
            f"Style: ProgBar,Inter,10,{color},{color},&H00000000,&H00000000,"
            "0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
        )
    ]


def progress_bar_dialogues(duration: float, color: str = "&H0000E5FF") -> list[str]:
    """Sleek 8px animated retention progress bar using single-line ASS \\p1 + \\clip animation."""
    dur = float(duration or 0.0)
    if dur <= 0.05:
        return []
    dur_ms = max(100, int(round(dur * 1000.0)))
    h = PROGRESS_BAR_HEIGHT_PX
    y0 = PLAY_RES_Y - h
    y1 = PLAY_RES_Y
    bar_rect = f"m 0 0 l {PLAY_RES_X} 0 l {PLAY_RES_X} {h} l 0 {h}"
    return [
        (
            f"Dialogue: 5,0:00:00.00,{_fmt_time(dur)},ProgBar,,0,0,0,"
            f"{{\\an7\\pos(0,{y0})\\bord0\\shad0\\1c{color}"
            f"\\clip(0,{y0},1,{y1})\\t(0,{dur_ms},\\clip(0,{y0},{PLAY_RES_X},{y1}))"
            f"\\p1}}{bar_rect}{{\\p0}}\n"
        )
    ]


def plan_sfx_cues(
    clip_duration: float,
    *,
    hook_at: float | None = None,
    punch_at: float | None = None,
    zooms_in: Sequence[float] = (),
    zooms_out: Sequence[float] = (),
    graphics: Sequence[float] = (),
    cuts: Sequence[float] = (),
    gain_db: float = SFX_GAIN_DB,
) -> list[SfxCue]:
    """The effects of a clip, each at the moment something happens on screen (HS6): the hook appears, the punch line
    starts, a zoom step, a picture appears. At most one per 3 s of the clip and never two within 1.5 s. Every picture has its
    sound (HS7), so pictures come right after the hook. A cut of the picture (`cuts`) comes last, where nothing else is near.
    A moment whose effect file cannot be used is passed over (HS8)."""
    dur = float(clip_duration or 0.0)
    most = int(dur / SFX_CLIP_S_PER_CUE + 1e-9)
    moments = (
        [("hook", hook_at)] + [("graphic", t) for t in sorted(graphics)] + [("punch", punch_at)]
        + [("zoom", t) for t in sorted(zooms_in)]
    )
    cues: list[SfxCue] = []

    def place(kind: str, t: float | None, gap: float = SFX_MIN_GAP_S) -> None:
        if t is None or len(cues) >= most or not 0.0 <= t <= dur - 0.3:
            return
        if any(abs(t - c.time_s) < gap for c in cues):
            return
        name = SFX_OF[kind]
        path = sfx_path(name)
        if path is not None:
            cues.append(SfxCue(name=name, path=path, time_s=round(float(t), 3), gain_db=gain_db))

    for kind, t in moments:
        place(kind, t)
    for t in sorted(zooms_out):   # the step back is a quieter event: only to reach the two effects of the rule
        if len(cues) >= 2:
            break
        place("zoom", t)
    for t in sorted(cuts):
        place("cut", t, CUT_GAP_S)
    cues.sort(key=lambda c: c.time_s)
    return cues


def resolve_visual_overlays(
    unit: dict,
    job_dir: Path | None,
    *,
    enabled: bool = True,
    max_overlays: int = 2,
    clip_duration: float = 0.0,
) -> list[dict]:
    """Resolve optional B-roll visual overlays strictly without blocking or network failures.

    Only returns overlays when:
      1. `unit["visual_overlays"]` already references existing local image files, OR
      2. `unit["visual_overlay_plans"]` is populated AND `edits.visuals.pexels_key()` is
         configured (fetched safely with fallback to empty on any error/offline host).
    """
    if not enabled or max_overlays <= 0:
        return []

    ready: list[dict] = []
    raw_items = unit.get("visual_overlays") or []
    for item in raw_items:
        if len(ready) >= max_overlays:
            break
        if not isinstance(item, dict):
            continue
        img_p = item.get("image_path") or item.get("path")
        if not img_p or not Path(str(img_p)).exists():
            continue
        start = max(0.0, float(item.get("start", 3.5)))
        end = float(item.get("end", start + 2.2))
        if clip_duration > 0:
            end = min(end, clip_duration - 0.3)
        if end - start < 0.4:
            continue
        ready.append(
            {
                "image_path": str(img_p),
                "start": round(start, 3),
                "end": round(end, 3),
                "x": float(item.get("x", 0.5)),
                "y": float(item.get("y", 0.24)),
                "scale": float(item.get("scale", 0.58)),
                "animation": str(item.get("animation", "ping")),
            }
        )

    plans = unit.get("visual_overlay_plans") or []
    if len(ready) < max_overlays and plans and job_dir is not None:
        try:
            from ..edits import visuals as visuals_mod

            if visuals_mod.pexels_key():
                for pl in plans:
                    if len(ready) >= max_overlays:
                        break
                    query = str(pl.get("query", "")).strip()
                    if not query:
                        continue
                    fetched = visuals_mod.fetch_pexels(query, job_dir)
                    if not fetched or not Path(fetched).exists():
                        continue
                    start = max(3.0, float(pl.get("start", 3.5)))
                    end = float(pl.get("end", start + 2.2))
                    if clip_duration > 0:
                        end = min(end, clip_duration - 0.3)
                    if end - start < 0.4:
                        continue
                    ready.append(
                        {
                            "image_path": fetched,
                            "start": round(start, 3),
                            "end": round(end, 3),
                            "x": float(pl.get("x", 0.5)),
                            "y": float(pl.get("y", 0.24)),
                            "scale": float(pl.get("scale", 0.58)),
                            "animation": str(pl.get("animation", "ping")),
                        }
                    )
        except Exception:  # noqa: BLE001 — strict non-blocking fallback to kinetic callouts
            pass

    return ready[:max_overlays]
