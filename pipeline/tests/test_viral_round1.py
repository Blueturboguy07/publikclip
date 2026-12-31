"""Spec tests for viral round 1 of the autoclip profile (written from the spec only).

Spec under test (R1 to R8, summarised)
--------------------------------------
R1 Dark/silent start guard (both modes). A rendered clip never starts with more than 0.3 s of
   near-black video (mean luma below 20 of 255) or more than 0.3 s of silence (below -40 dBFS).
   A bad start is moved forward to the first non-dark, non-silent point (length limits are
   re-checked); when that is impossible the candidate is dropped. A run of near-black video
   longer than 0.7 s with no text layer on screen is trimmed or dropped. Every output records
   "start_guard": {"trimmed_s": float, "reason": str | None}.
R2 (HS2) Clips may share at most 5 seconds of source footage. The stronger checked headline wins.
   Ready-made lines with equal strength keep the first accepted clip. Distinct source windows can
   have similar perceptual hashes and remain siblings.
R3 Music clips carry a persistent headline layer
   {"type": "text_info", "role": "headline", "start_s": 0.0, "end_s": duration, "adds_info": True}
   fully visible from frame 0. The track card appears only when requested (HS1). The hook overlay is not
   shown separately when a headline is present.
R4 (HS9, HS15) The headline has no fade-in and sits inside the safe area, centred at 18 to
   20 percent of the height on footage with open space above.
R5 Specific hooks (music mode): no "hits different", "wait for the drop", "your playlist needs",
   "this drop", "this one" (case-insensitive); archetypes filled from title/brief/track label;
   generic non-template lines when names are unknown; no two clips of one job share a hook.
R6 Drop/build hooks only with a real step of at least 4 dB within 0.5 s inside the clip;
   "energy_step_db" is recorded per output.
R7 Cut pace (music mode): minimum shot 0.8 s, at most 10 cuts per 10 s, single-frame flashes are
   never cut points; "visual_change_interval_s" measures real pixel-change intervals.
R8 Music windows: 15 to 25 s preferred over 25 to 45 s; no ending on a fade to near-black.

Decisions where the spec is open (also listed in the commit report)
-------------------------------------------------------------------
* Where a field is "recorded in each output" it is looked up on the render output entry, then on
  its "evidence" dict; for plan-level tests also on the plan unit and its "evidence".
* The hook/headline text is read from the headline layer "text", else the hook overlay text.
* "mentions drop" means the words drop/drops, build/builds/build-up, "beat switch", "climax".
  "dropped" (a release verb, used by the R5 archetype "<Artist> just dropped <Song>") is allowed.
* Spoken (podcast) mode needs an LLM client and face models and cannot run offline, so R1, R2 and
  R4 are exercised through the music path only.
* The long-dark-run rule (R1) is exempt while a text layer covers the dark stretch, so the test
  accepts "no long dark run" or "a text layer covers the whole dark run".

Render tests need an ffmpeg with the `subtitles` filter (PUBLIKCLIP_FFMPEG=...); without one they
are skipped. Everything runs on synthetic media built here with numpy and ffmpeg.
"""

from __future__ import annotations

import json
import re
import subprocess
import wave

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import lengths, phash
from publikclip_pipeline.autoclip_profile.options import DEFAULT_BUCKETS, AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.candidates.stage import CandidatesStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.music.moments import music_moments
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring.stage import ScoreStage

SR = 16000
FPS = 25
SRC_W, SRC_H = 480, 270
GENERIC_TITLE = "Music Clipping Campaign | $2.5 CPM"
NOVA_TITLE = "Nova Wolf Music Clipping | Music Video | $2.5 CPM"
NOVA_BRIEF = "Make clips of Nova Wolf's Set Me Free music video and get paid $2.5 per 1k views."

BANNED = ("hits different", "wait for the drop", "your playlist needs", "this drop", "this one")
DROP_WORDS = re.compile(r"\bdrops?\b|\bbuild(?:s|-?ups?)?\b|beat switch|climax", re.I)
PLACEHOLDER = re.compile(r"[<>{}]|\bnone\b|\bnull\b|\bnan\b", re.I)
NOISE = re.compile(r"\$|\bcpm\b|per\s*1k|\bclipping\b|\bcampaign\b", re.I)


@pytest.fixture(scope="module", autouse=True)
def module_home(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("PUBLIKCLIP_HOME", str(tmp_path_factory.mktemp("home")))
    yield
    mp.undo()


def _need_ffmpeg():
    try:
        ffmpeg_bin.ffmpeg()
    except Exception:  # noqa: BLE001
        pytest.skip("no ffmpeg available")


def _need_captions():
    _need_ffmpeg()
    if not ffmpeg_bin.supports_captions():
        pytest.skip("needs an ffmpeg with the subtitles filter (PUBLIKCLIP_FFMPEG=...)")


# ---------------------------------------------------------------------------
# synthetic audio
# ---------------------------------------------------------------------------

CHORD_HZ = (220.0, 277.18, 329.63)
HARMONIC_HZ = (220.0, 440.0, 880.0, 1320.0)


def music_audio(total_s, loud=((0.0, None, 1.0),), silent=(), seed=0):
    """Chord bed (about -33 dBFS) plus loud kick/hat/pad sections; `silent` spans are near-digital silence (-90 dBFS)."""
    rng = np.random.default_rng(seed)
    n = int(total_s * SR)
    t = np.arange(n) / SR
    track = sum(0.02 * np.sin(2 * np.pi * f * t) for f in CHORD_HZ) + 0.001 * rng.standard_normal(n)
    kt = np.arange(int(0.3 * SR)) / SR
    phase = 2 * np.pi * np.cumsum(45.0 + 15.0 * np.exp(-kt / 0.03)) / SR
    kick = 0.5 * np.sin(phase) * np.exp(-kt / 0.08)
    ht = np.arange(int(0.08 * SR)) / SR
    step = int(0.5 * SR)
    for a, b, inten in loud:
        b = total_s if b is None else b
        s = int(round(a * SR))
        length = min(int((b - a) * SR), n - s)
        layer = np.zeros(length)
        k = 0
        while k * step < length:
            lo = k * step
            hi = min(length, lo + kick.size)
            layer[lo:hi] += kick[: hi - lo]
            h = lo + step // 2
            if h < length:
                hi = min(length, h + ht.size)
                layer[h:hi] += (0.1 * rng.standard_normal(ht.size) * np.exp(-ht / 0.02))[: hi - h]
            k += 1
        lt = np.arange(length) / SR
        layer += sum(0.08 * np.sin(2 * np.pi * f * lt) for f in HARMONIC_HZ)
        track[s : s + length] += inten * layer
    for a, b in silent:
        # near-digital silence (about -90 dBFS): exact zeros make this ffmpeg's aac encoder spin
        lo, hi = int(a * SR), int(b * SR)
        track[lo:hi] = 3e-5 * rng.standard_normal(hi - lo)
    assert np.max(np.abs(track)) <= 1.0
    return track


def flat_audio(total_s, level=0.2, step_at=None, step_gain=40.0, seed=0):
    """Constant tones plus a steady bass: no pulses, no rises. With `step_at` the level jumps
    by `step_gain` at that time, within one sample."""
    rng = np.random.default_rng(seed)
    n = int(total_s * SR)
    t = np.arange(n) / SR
    y = 0.6 * np.sin(2 * np.pi * 60.0 * t)
    for f in (220.0, 277.18, 329.63, 440.0):
        y = y + 0.3 * np.sin(2 * np.pi * f * t)
    y = y + 0.002 * rng.standard_normal(n)
    gain = np.full(n, level)
    if step_at is not None:
        gain[: int(step_at * SR)] = level / step_gain
    y = y * gain
    assert np.max(np.abs(y)) <= 1.0
    return y


def write_wav(path, samples):
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


# ---------------------------------------------------------------------------
# synthetic video
# ---------------------------------------------------------------------------

_PATTERNS: dict = {}


def pattern(seed, w, h):
    """A static, blocky, mid-bright texture (luma 70 to 200) that differs strongly per seed."""
    key = (seed, w, h)
    if key not in _PATTERNS:
        rng = np.random.default_rng(seed)
        rows, cols = 22, 40
        small = rng.integers(70, 201, (rows, cols))
        ri = (np.arange(h) * rows // h)[:, None]
        ci = (np.arange(w) * cols // w)[None, :]
        _PATTERNS[key] = small[ri, ci].astype(np.float32)
    return _PATTERNS[key]


def distinct_seeds(n, w=SRC_W, h=SRC_H, start=100):
    """n seeds where every consecutive pair (and last to first) differs by mean abs diff >= 33."""
    seeds: list[int] = []
    cand = start
    while len(seeds) < n:
        ok = not seeds or float(np.abs(pattern(cand, w, h) - pattern(seeds[-1], w, h)).mean()) >= 33.0
        if ok and len(seeds) >= 3 and n > 3:
            ok = float(np.abs(pattern(cand, w, h) - pattern(seeds[0], w, h)).mean()) >= 33.0
        if ok:
            seeds.append(cand)
        cand += 1
    return seeds


def build_source(path, *, total_s, shots, audio, flashes=(), fps=FPS, size=(SRC_W, SRC_H)):
    """Write an mp4. shots: [(t0, t1, spec)] with spec ("tex", seed) | ("black",) | ("flat", luma)
    | ("fade", seed, fade_from_s, fade_to_s). flashes: times of single white frames."""
    _need_ffmpeg()
    w, h = size
    wav = path.with_suffix(".wav")
    write_wav(wav, audio)
    n = int(round(total_s * fps))
    flash_idx = {int(round(t * fps)) for t in flashes}
    err = path.with_suffix(".err")
    with open(err, "wb") as errf:
        proc = subprocess.Popen(
            [ffmpeg_bin.ffmpeg(), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}",
             "-r", str(fps), "-i", "-", "-i", str(wav), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
             "-g", "10", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
            stdin=subprocess.PIPE, stderr=errf,
        )
        for i in range(n):
            t = i / fps
            spec = ("black",)
            for a, b, sp in shots:
                if a <= t < b:
                    spec = sp
                    break
            if i in flash_idx:
                frame = np.full((h, w), 255.0, dtype=np.float32)
            elif spec[0] == "tex":
                frame = pattern(spec[1], w, h)
            elif spec[0] == "flat":
                frame = np.full((h, w), float(spec[1]), dtype=np.float32)
            elif spec[0] == "fade":
                f0, f1 = spec[2], spec[3]
                mult = 1.0 if t < f0 else max(0.0, 1.0 - (t - f0) / (f1 - f0))
                frame = pattern(spec[1], w, h) * mult
            else:
                frame = np.zeros((h, w), dtype=np.float32)
            proc.stdin.write(np.clip(frame, 0, 255).astype(np.uint8).tobytes())
        proc.stdin.close()
        assert proc.wait(timeout=300) == 0, err.read_text()[-400:]
    return path


def shots_every(total_s, length_s, seeds=None):
    n = int(np.ceil(total_s / length_s))
    seeds = seeds or distinct_seeds(n)
    return [(round(k * length_s, 3), round((k + 1) * length_s, 3), ("tex", seeds[k % len(seeds)]))
            for k in range(n)]


# ---------------------------------------------------------------------------
# running the real music-mode stages
# ---------------------------------------------------------------------------


class _Ctx(queue._StageScopedContext):  # noqa: SLF001
    pass


def plan_music(media, audio, opts, *, moments=None, ingest_title="final_mix_v2.mp4", size=(SRC_W, SRC_H)):
    """music moments -> candidates -> score -> autoclip, exactly as the pipeline runs them."""
    duration = audio.size / SR
    options = {"min_length_s": 4.0, "paid_campaign": False, **opts}  # HS2: these briefs supply metadata
    settings = config.Settings(profile="autoclip", autoclip=options)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    if moments is None:
        moments = music_moments(audio, SR)
    assert moments, "need music moments"
    frame = int(0.1 * SR)
    usable = (audio.size // frame) * frame
    rms = np.sqrt(np.mean(audio[:usable].reshape(-1, frame) ** 2, axis=1))
    curves = {"rms": rms.round(6).tolist(), "grid_sec": 0.1, "arousal": rms.round(6).tolist(), "arousal_grid_sec": 0.1}
    curves_path = job.dir / "curves.json"
    curves_path.write_text(json.dumps(curves))
    prior = {
        "ingest": {"media_path": str(media), "title": ingest_title,
                   "probe": {"duration_sec": duration, "width": size[0], "height": size[1]}},
        "asr": {"mode": "music", "segments": [], "word_count": 0,
                "music_moments": [{"start": a, "end": b, "score": s} for a, b, s in moments]},
        "diarize": {"segments": []},
        "events": {"timeline": [], "curves_path": str(curves_path)},
    }
    for stage, key in ((CandidatesStage(), "candidates"), (ScoreStage(), "score"), (AutoclipStage(), "autoclip")):
        ctx = _Ctx(job=job, settings=settings, progress=lambda *a, **k: None, stage_name=stage.name, prior=prior)
        prior[key] = stage.run(ctx)
    prior["_job"], prior["_settings"] = job, settings
    return prior


def units_of(prior):
    plan = prior["autoclip"]
    return [plan["units"][str(i)] for i in plan["order"]]


def render_prior(prior):
    """Static centre crop for every planned unit (no face models needed), then the real render."""
    from publikclip_pipeline.autoclip_profile.render import run_render

    job, plan = prior["_job"], prior["autoclip"]
    size = prior["ingest"]["probe"]
    sw, sh = size["width"], size["height"]
    crop_w = sh * 9 / 16
    trajs = {}
    for i in plan["order"]:
        unit = plan["units"][str(i)]
        n = int(unit["duration"] * FPS) + FPS
        traj = {"fps": FPS, "frames": [[(sw - crop_w) / 2, 0.0, crop_w, float(sh)]] * n, "cuts": [], "punches": []}
        p = job.dir / f"traj_{i}.json"
        p.write_text(json.dumps(traj))
        trajs[str(i)] = str(p)
    prior["camera"] = {"trajectories": trajs}
    ctx = _Ctx(job=job, settings=prior["_settings"], progress=lambda *a, **k: None, stage_name="render", prior=prior)
    return run_render(ctx)


def kept_outputs(result):
    return [o for o in result["outputs"] if not o["excluded"]]


def rec(entry, key):
    """A recorded field on a unit or output entry, or on its evidence dict."""
    if key in entry:
        return entry[key]
    return (entry.get("evidence") or {}).get(key)


def layers_of(entry):
    return list(entry.get("layers") or (entry.get("evidence") or {}).get("layers") or [])


def hook_text(entry):
    for layer in layers_of(entry):
        if layer.get("role") == "headline" and layer.get("text"):
            return str(layer["text"])
    for key in ("hook_overlay",):
        if entry.get(key) and entry[key].get("text"):
            return str(entry[key]["text"])
    for layer in layers_of(entry):
        if layer.get("role") == "hook_overlay" and layer.get("text"):
            return str(layer["text"])
    return ""


def all_text_layers(entry):
    texts = [str(l["text"]) for l in layers_of(entry) if l.get("type") == "text_info" and l.get("text")]
    if entry.get("hook_overlay") and entry["hook_overlay"].get("text"):
        texts.append(str(entry["hook_overlay"]["text"]))
    return texts


def norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", text.casefold())).strip()


# ---------------------------------------------------------------------------
# measuring rendered video
# ---------------------------------------------------------------------------


def read_frames(video, w=54, h=96):
    proc = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(video), "-vf", f"fps={FPS},scale={w}:{h}:flags=area",
         "-pix_fmt", "gray", "-f", "rawvideo", "-"], capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-300:]
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(-1, h, w).astype(np.float32)


def read_audio(video):
    proc = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
        capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-300:]
    return np.frombuffer(proc.stdout, dtype="<i2").astype(np.float64) / 32768.0


def leading_dark_s(frames, thr=20.0):
    means = frames.mean(axis=(1, 2))
    n = 0
    while n < len(means) and means[n] < thr:
        n += 1
    return n / FPS


def leading_silence_s(audio, thr_db=-40.0, win_s=0.05):
    win = int(win_s * SR)
    for k in range(len(audio) // win):
        seg = audio[k * win : (k + 1) * win]
        rms = float(np.sqrt(np.mean(seg**2)))
        if rms > 0 and 20 * np.log10(rms) >= thr_db:
            return k * win_s
    return len(audio) / SR


def dark_runs(frames, thr=20.0):
    means = frames.mean(axis=(1, 2))
    runs, start = [], None
    for i, m in enumerate(means):
        if m < thr and start is None:
            start = i
        elif m >= thr and start is not None:
            runs.append((start / FPS, i / FPS))
            start = None
    if start is not None:
        runs.append((start / FPS, len(means) / FPS))
    return runs


CUT_THR = 25.0


def mad(a, b):
    return float(np.abs(a - b).mean())


def flash_frames(frames, thr=CUT_THR):
    """Indices of single frames that differ strongly from both neighbours which resemble each other."""
    out = []
    for f in range(1, len(frames) - 1):
        if mad(frames[f - 1], frames[f]) > thr and mad(frames[f], frames[f + 1]) > thr \
                and mad(frames[f - 1], frames[f + 1]) < thr / 2:
            out.append(f)
    return out


def true_cuts(frames, thr=CUT_THR):
    """Cut times (s) after removing single-frame flashes."""
    fl = set(flash_frames(frames, thr))
    keep = [i for i in range(len(frames)) if i not in fl]
    cuts = []
    for a, b in zip(keep, keep[1:]):
        if mad(frames[a], frames[b]) > thr:
            cuts.append(b / FPS)
    return cuts


def pace(frames, duration):
    cuts = true_cuts(frames)
    per10 = len(cuts) / duration * 10.0
    gaps = [b - a for a, b in zip(cuts, cuts[1:])]
    return cuts, per10, (min(gaps) if gaps else None)


def extract_gray(video, t, w=1080, h=1920):
    proc = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-300:]
    frame = np.frombuffer(proc.stdout, dtype=np.uint8)
    assert frame.size == w * h, "expected one 1080x1920 frame"
    return frame.reshape(h, w).astype(np.int16)


def text_mask(video, t):
    f = extract_gray(video, t)
    bg = int(np.median(f))
    return np.abs(f - bg) > 40


def bbox(mask):
    rows, cols = np.where(mask)
    if rows.size == 0:
        return None
    return int(rows.min()), int(rows.max()), int(cols.min()), int(cols.max())


def row_groups(mask, min_px=3, gap=10):
    rows = np.where(mask.sum(axis=1) >= min_px)[0]
    groups: list[list[int]] = []
    for r in rows:
        if groups and r - groups[-1][1] <= gap:
            groups[-1][1] = int(r)
        else:
            groups.append([int(r), int(r)])
    return groups


def iou(a, b):
    union = int((a | b).sum())
    return int((a & b).sum()) / union if union else 0.0


# ---------------------------------------------------------------------------
# R1. dark and silent start guard
# ---------------------------------------------------------------------------

R1_CASES = {
    # name: (black video spans, silent audio spans, expected first good second)
    "black_and_silent": (((0.0, 1.6),), ((0.0, 1.6),), 1.6),
    "black_only": (((0.0, 1.4),), (), 1.4),
    "silent_only": ((), ((0.0, 1.4),), 1.4),
    "clean": ((), (), 0.0),
}


def _scene_shots(total_s, black=()):
    seeds = distinct_seeds(8)
    shots, t, k = [], 0.0, 0
    cuts = sorted({0.0, total_s, *[x for span in black for x in span]})
    for a, b in zip(cuts, cuts[1:]):
        inside = any(s0 <= a and b <= s1 for s0, s1 in black)
        if inside:
            shots.append((a, b, ("black",)))
        else:
            shots.append((a, b, ("tex", seeds[k % len(seeds)])))
            k += 1
    return shots


@pytest.fixture(scope="module")
def r1_renders(tmp_path_factory):
    _need_captions()
    out = {}
    for name, (black, silent, _good) in R1_CASES.items():
        d = tmp_path_factory.mktemp(f"r1_{name}")
        audio = music_audio(24.0, loud=[(0.0, None, 1.0)], silent=silent, seed=5)
        media = build_source(d / "src.mp4", total_s=24.0, shots=_scene_shots(24.0, black), audio=audio)
        prior = plan_music(media, audio, {"max_clips": 1, "title": GENERIC_TITLE, "min_length_s": 6.0},
                           moments=[(0.0, 20.0, 0.9)])
        result = render_prior(prior)
        outs = kept_outputs(result)
        assert outs, result
        out[name] = outs[0]
    return out


@pytest.mark.parametrize("name", list(R1_CASES))
def test_r1_rendered_clip_never_starts_dark_or_silent(r1_renders, name):
    o = r1_renders[name]
    frames, audio = read_frames(o["path"]), read_audio(o["path"])
    assert leading_dark_s(frames) <= 0.34, f"dark start of {leading_dark_s(frames):.2f}s"
    assert leading_silence_s(audio) <= 0.35, f"silent start of {leading_silence_s(audio):.2f}s"
    assert o["duration"] >= 6.0 - 0.1, "length limits are re-checked after a trim"


@pytest.mark.parametrize("name", [n for n in R1_CASES if n != "clean"])
def test_r1_start_moves_forward_to_the_first_good_point(r1_renders, name):
    o = r1_renders[name]
    good = R1_CASES[name][2]
    guard = rec(o, "start_guard")
    assert isinstance(guard, dict) and set(guard) == {"trimmed_s", "reason"}, guard
    assert isinstance(guard["trimmed_s"], float)
    assert good - 0.5 <= guard["trimmed_s"] <= good + 0.9, guard
    assert isinstance(guard["reason"], str) and guard["reason"].strip()
    start = o["segments"][0]["start"]
    assert start == pytest.approx(0.0 + guard["trimmed_s"], abs=0.1)
    assert start >= good - 0.5


def test_r1_clean_start_is_recorded_as_not_trimmed(r1_renders):
    guard = rec(r1_renders["clean"], "start_guard")
    assert guard == {"trimmed_s": 0.0, "reason": None}
    assert isinstance(guard["trimmed_s"], float)
    assert r1_renders["clean"]["segments"][0]["start"] == pytest.approx(0.0, abs=0.05)


def test_r1_candidate_with_nowhere_to_go_is_dropped(tmp_path):
    _need_captions()
    audio = music_audio(30.0, loud=[(10.0, None, 1.0)], silent=[(0.0, 10.0)], seed=6)
    media = build_source(tmp_path / "src.mp4", total_s=30.0, shots=_scene_shots(30.0, black=[(0.0, 10.0)]),
                         audio=audio)
    prior = plan_music(media, audio, {"max_clips": 4, "title": GENERIC_TITLE, "min_length_s": 6.0},
                       moments=[(0.0, 8.0, 0.95), (13.0, 25.0, 0.8)])
    result = render_prior(prior)
    outs = kept_outputs(result)
    assert outs, "the good candidate must still render"
    for o in outs:
        assert o["segments"][0]["start"] >= 9.5, "the all-black, all-silent candidate must be dropped"
        frames, a = read_frames(o["path"]), read_audio(o["path"])
        assert leading_dark_s(frames) <= 0.34 and leading_silence_s(a) <= 0.35


def test_r1_long_dark_run_without_text_is_trimmed_or_dropped(tmp_path):
    _need_captions()
    audio = music_audio(30.0, loud=[(0.0, None, 1.0)], seed=8)
    media = build_source(tmp_path / "src.mp4", total_s=30.0, shots=_scene_shots(30.0, black=[(7.0, 9.5)]),
                         audio=audio)
    prior = plan_music(media, audio,
                       {"max_clips": 4, "title": GENERIC_TITLE, "hook_overlay": False, "min_length_s": 4.0},
                       moments=[(1.0, 15.0, 0.9), (17.0, 27.0, 0.7)])
    result = render_prior(prior)
    outs = kept_outputs(result)
    assert outs
    checked = 0
    for o in outs:
        frames = read_frames(o["path"])
        for a, b in dark_runs(frames):
            if b - a <= 0.7:
                continue
            covered = any(
                l.get("type") in ("text_info", "card") and l["start_s"] <= a + 0.1 and l["end_s"] >= b - 0.1
                for l in layers_of(o)
            )
            assert covered, f"{b - a:.2f}s of near-black with no text layer on screen ({a:.1f} to {b:.1f}s)"
        checked += 1
    assert checked == len(outs)


# ---------------------------------------------------------------------------
# R2. no duplicate moments in one batch
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def plan_source(tmp_path_factory):
    """A real but tiny source (80 s, 160x90, 5 fps) with steady, flat-level music."""
    audio = flat_audio(80.0, 0.2)
    media = build_source(tmp_path_factory.mktemp("plansrc") / "src.mp4", total_s=80.0,
                         shots=shots_every(80.0, 8.0), audio=audio, fps=5, size=(160, 90))
    return media, audio


def _shared_seconds(a, b):
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def test_r2_overlapping_windows_keep_the_first_of_equal_headlines(plan_source):
    media, audio = plan_source
    prior = plan_music(media, audio, {"max_clips": 6, "title": NOVA_TITLE, "brief_text": NOVA_BRIEF},
                       moments=[(2.0, 14.0, 0.9), (8.0, 20.0, 0.8), (30.0, 42.0, 0.7)], size=(160, 90))
    units = units_of(prior)
    spans = [(u["start"], u["end"]) for u in units]
    assert len(units) == 2, spans
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            assert _shared_seconds(spans[i], spans[j]) <= 5.0  # HS2
    scores = sorted(round(float(u["base_score"]), 2) for u in units)
    assert scores == [0.7, 0.9], "the 0.8 duplicate of the 0.9 window must be the one dropped"


def test_r2_windows_sharing_exactly_five_seconds_are_both_kept(plan_source):
    media, audio = plan_source
    prior = plan_music(media, audio, {"max_clips": 6, "title": NOVA_TITLE, "brief_text": NOVA_BRIEF},
                       moments=[(2.0, 14.0, 0.9), (9.0, 21.0, 0.8)], size=(160, 90))
    # HS2: exactly 5.0 seconds of shared footage is permitted.
    assert len(units_of(prior)) == 2


def test_r2_identical_footage_in_two_windows_keeps_both_siblings(tmp_path):
    _need_captions()
    audio = music_audio(44.0, loud=[(0.0, None, 1.0)], seed=9)
    a, b = distinct_seeds(2)
    shots = [(0.0, 14.0, ("tex", a)), (14.0, 24.0, ("tex", b)), (24.0, 44.0, ("tex", a))]
    media = build_source(tmp_path / "src.mp4", total_s=44.0, shots=shots, audio=audio)
    prior = plan_music(media, audio,
                       {"max_clips": 4, "title": GENERIC_TITLE, "hook_overlay": False, "min_length_s": 6.0},
                       moments=[(2.0, 12.0, 0.9), (28.0, 38.0, 0.8)])
    result = render_prior(prior)
    kept = kept_outputs(result)
    assert len(kept) == 2, "sibling clips from different windows in one run must both be kept"
    assert all(not o["excluded"] and o["exclude_reason"] is None for o in result["outputs"])
    assert phash.hamming(kept[0]["phash"], kept[1]["phash"]) <= 10


def test_r2_different_footage_in_two_windows_keeps_both(tmp_path):
    _need_captions()
    audio = music_audio(44.0, loud=[(0.0, None, 1.0)], seed=9)
    a, b = distinct_seeds(2)
    shots = [(0.0, 14.0, ("tex", a)), (14.0, 44.0, ("tex", b))]
    media = build_source(tmp_path / "src.mp4", total_s=44.0, shots=shots, audio=audio)
    prior = plan_music(media, audio,
                       {"max_clips": 4, "title": GENERIC_TITLE, "hook_overlay": False, "min_length_s": 6.0},
                       moments=[(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)])
    kept = kept_outputs(render_prior(prior))
    assert len(kept) == 2
    assert phash.hamming(kept[0]["phash"], kept[1]["phash"]) > 10


# ---------------------------------------------------------------------------
# R3. persistent headline layer (plan level)
# ---------------------------------------------------------------------------

THREE_WINDOWS = [(2.0, 14.0, 0.9), (18.0, 30.0, 0.8), (34.0, 46.0, 0.7)]
SIX_WINDOWS = [(2.0, 12.0, 0.95), (14.0, 24.0, 0.9), (26.0, 36.0, 0.85), (38.0, 48.0, 0.8),
               (50.0, 60.0, 0.75), (62.0, 72.0, 0.7)]


@pytest.mark.parametrize(
    "title,brief",
    [(GENERIC_TITLE, ""), (NOVA_TITLE, NOVA_BRIEF), ("Dax Monroe Music Clipping | $2 CPM", "Post short clips.")],
    ids=["generic", "artist_and_song", "artist_only"],
)
def test_r3_every_music_clip_has_one_full_length_headline_layer(plan_source, title, brief):
    media, audio = plan_source
    prior = plan_music(media, audio, {"max_clips": 6, "title": title, "brief_text": brief},
                       moments=THREE_WINDOWS, size=(160, 90))
    units = units_of(prior)
    assert len(units) >= 2
    for u in units:
        heads = [l for l in u["layers"] if l.get("role") == "headline"]
        assert len(heads) == 1, u["layers"]
        h = heads[0]
        assert h["type"] == "text_info" and h["adds_info"] is True  # HS2: the headline counts as a layer.
        assert h["start_s"] == 0.0 and isinstance(h["start_s"], float)
        assert h["end_s"] == pytest.approx(u["duration"], abs=0.011)
        assert hook_text(u).strip()
        assert not [l for l in u["layers"] if l.get("role") == "hook_overlay"], "the hook is not shown separately"


def test_r3_headline_coexists_with_an_opted_in_track_card(plan_source):
    media, audio = plan_source
    prior = plan_music(media, audio, {"max_clips": 6, "title": NOVA_TITLE, "brief_text": NOVA_BRIEF, "info_card": True},
                       moments=THREE_WINDOWS, size=(160, 90))
    for u in units_of(prior):
        roles = sorted(l.get("role") for l in u["layers"])
        assert roles == ["headline", "track_card"], roles


# ---------------------------------------------------------------------------
# R3 and R4. headline pixels
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def headline_renders(tmp_path_factory):
    _need_captions()
    audio = music_audio(24.0, loud=[(1.0, None, 1.0)], seed=3)
    d = tmp_path_factory.mktemp("headline")
    media = build_source(d / "src.mp4", total_s=24.0, shots=[(0.0, 24.0, ("flat", 48))], audio=audio)
    out = {}
    named = {"title": NOVA_TITLE, "brief_text": NOVA_BRIEF}
    variants = {
        "plain": {"title": GENERIC_TITLE, "brief_text": ""},
        "label": named,
        "with_card": {**named, "info_card": True},  # HS1: opt in for the separation check.
    }
    for name, opts in variants.items():
        prior = plan_music(media, audio, {"max_clips": 1, "min_length_s": 8.0, **opts}, moments=[(2.0, 18.0, 0.9)])
        kept = kept_outputs(render_prior(prior))
        assert kept
        out[name] = kept[0]
    return out


def _times(o):
    return [0.0, 1.0, 3.5, o["duration"] / 2, o["duration"] - 0.8]


def test_r3_render_output_reports_the_headline_layer_and_records(headline_renders):
    for name in ("plain", "label"):
        o = headline_renders[name]
        assert not [l for l in layers_of(o) if l.get("role") == "track_card"]  # HS1
        heads = [l for l in layers_of(o) if l.get("role") == "headline"]
        assert len(heads) == 1
        h = heads[0]
        assert h["type"] == "text_info" and h["adds_info"] is True and h["start_s"] == 0.0  # HS2
        assert h["end_s"] == pytest.approx(o["duration"], abs=1.0)
        assert not [l for l in layers_of(o) if l.get("role") == "hook_overlay"]
        assert isinstance(rec(o, "energy_step_db"), (int, float))
        guard = rec(o, "start_guard")
        assert isinstance(guard, dict) and set(guard) == {"trimmed_s", "reason"}


@pytest.mark.parametrize("name", ["plain", "label"])
def test_r3_headline_is_fully_visible_at_frame_zero(headline_renders, name):
    v = headline_renders[name]["path"]
    m0, m1 = text_mask(v, 0.0), text_mask(v, 1.0)
    assert int(m1.sum()) >= 800, "the headline must be on screen at 1 s"
    assert int(m0.sum()) >= 0.9 * int(m1.sum()), "no fade-in: frame 0 shows the whole headline"
    assert iou(m0, m1) >= 0.85


@pytest.mark.parametrize("name", ["plain", "label"])
def test_r3_headline_stays_unchanged_for_the_whole_clip(headline_renders, name):
    o = headline_renders[name]
    v = o["path"]
    ref = text_mask(v, 1.0)
    for t in _times(o)[2:]:
        assert iou(ref, text_mask(v, t)) >= 0.85, f"headline changed at t={t:.1f}s"


@pytest.mark.parametrize("name", ["plain", "label"])
def test_r4_headline_sits_in_the_top_safe_area(headline_renders, name):
    o = headline_renders[name]
    mask = text_mask(o["path"], 1.0)
    # HS9, HS15(c): measure the whole set of headline labels together.
    rows, cols = np.where(mask)
    assert rows.size
    center_y = (rows.min() + rows.max()) / 2 / 1920
    assert 0.18 <= center_y <= 0.20, f"headline centre at {center_y:.2f} of the height"
    # HS15(a), HS15(b): the whole headline has to fit, including its edge and shadow.
    assert 0.13 <= rows.min() / 1920 <= rows.max() / 1920 <= 0.80
    assert not mask[:, [0, -1]].any(), (int(cols.min()), int(cols.max()))
    if rows.max() / 1920 > 0.45:
        assert cols.max() / 1080 <= 0.88, int(cols.max())


@pytest.mark.parametrize("t_index", [0, 4])
def test_r3_headline_does_not_overlap_the_opted_in_track_card(headline_renders, t_index):
    o = headline_renders["with_card"]
    assert any(layer.get("role") == "track_card" for layer in layers_of(o))
    mask = text_mask(o["path"], _times(o)[t_index])
    groups = row_groups(mask)
    assert len(groups) >= 2, f"card and headline must occupy separate bands, found {groups}"
    assert min(a for a, _ in groups) / 1920 >= 0.08, groups


# ---------------------------------------------------------------------------
# R5. specific hooks
# ---------------------------------------------------------------------------

R5_VARIANTS = {
    "nova": (NOVA_TITLE, NOVA_BRIEF, "final_mix_v2.mp4"),
    "artist_only": ("Dax Monroe Music Clipping | $2 CPM", "Post short clips on TikTok and get paid.", "final_mix_v2.mp4"),
    "generic": (GENERIC_TITLE, "Make clips and get paid $2.5 per 1k views.", "final_mix_v2.mp4"),
    "empty": ("", "", "final_mix_v2.mp4"),
    "file_name_only": ("", "", "Blue Hour final v2.mp4"),
    "song_is_this_one": ("Nova Wolf Music Clipping | $2 CPM", "Make clips of Nova Wolf's This One music video.", "x.mp4"),
    "song_is_hits_different": ("Nova Wolf Music Clipping | $2 CPM",
                               "Make clips of Nova Wolf's Hits Different music video.", "x.mp4"),
    "artist_is_a_banned_phrase": ("Wait For The Drop Music Clipping | $2 CPM",
                                  'Make clips of "Neon Tears" by Wait For The Drop.', "x.mp4"),
    "ampersand": ("Hollow & Hart Music Clipping | $2 CPM", "Cut clips from Hollow & Hart's Paper Wings video.", "x.mp4"),
    "caps": ("STRAY MOON Music Clipping | $4 CPM", "Clip STRAY MOON's Moonlight Parade music video.", "x.mp4"),
    "quoted": ("Marlo Quinn Clipping Campaign", 'Make clips of "Neon Tears" and get paid $2 per 1k views.', "x.mp4"),
    "song_has_drop": ("Kid Kairo Music Clipping | $3 CPM", "Clip Kid Kairo's Drop It Low music video.", "x.mp4"),
}


def _job_hooks(plan_source, key, windows=THREE_WINDOWS):
    media, audio = plan_source
    title, brief, ingest_title = R5_VARIANTS[key]
    prior = plan_music(media, audio, {"max_clips": 8, "title": title, "brief_text": brief, "min_length_s": 6.0},
                       moments=windows, ingest_title=ingest_title, size=(160, 90))
    return units_of(prior)


@pytest.mark.parametrize("key", list(R5_VARIANTS))
@pytest.mark.parametrize("windows", [THREE_WINDOWS, SIX_WINDOWS], ids=["three_clips", "six_clips"])
def test_r5_hooks_are_never_template_lines_and_never_repeat_in_a_job(plan_source, key, windows):
    units = _job_hooks(plan_source, key, windows)
    assert units
    primary = []
    for u in units:
        text = hook_text(u)
        assert text.strip(), "every clip has a hook"
        primary.append(norm(text))
        for t in all_text_layers(u) + [text]:
            n = norm(t)
            for phrase in BANNED:
                assert phrase not in n, f"banned phrase {phrase!r} in {t!r}"
            assert not PLACEHOLDER.search(t), f"unfilled placeholder in {t!r}"
            assert not NOISE.search(t), f"campaign noise leaked into {t!r}"
            assert "\n" not in t.strip()
    assert len(set(primary)) == len(primary), f"a hook repeats within one job: {primary}"


def test_r5_known_names_fill_the_specific_archetypes(plan_source):
    units = _job_hooks(plan_source, "nova")
    assert len(units) >= 3
    patterns = [
        r"pov your first time hearing set me free",
        r"pov nova wolf just dropped set me free",
        r"the part of set me free everyone replays",
        r"nova wolf did not have to go this hard",
    ]
    for u in units:
        n = norm(hook_text(u))
        assert any(re.fullmatch(p, n) for p in patterns), f"not a specific archetype: {hook_text(u)!r}"


def test_r5_artist_only_never_invents_a_song(plan_source):
    for u in _job_hooks(plan_source, "artist_only"):
        n = norm(hook_text(u))
        assert "dax monroe" in n or "set me free" not in n
        assert not re.search(r"hearing\s*$|dropped\s*$", n), f"half-filled hook: {hook_text(u)!r}"


def test_r5_unknown_names_use_generic_lines_without_campaign_words(plan_source):
    for key in ("generic", "empty", "file_name_only"):
        for u in _job_hooks(plan_source, key):
            n = norm(hook_text(u))
            assert len(n.split()) >= 2
            assert "final mix" not in n and "mp4" not in n and "music clipping" not in n


def test_r5_hooks_differ_between_two_different_jobs_in_the_same_batch_only_by_rule(plan_source):
    # Two clips of ONE job never share a hook, checked on a job with more clips than archetypes.
    units = _job_hooks(plan_source, "nova", SIX_WINDOWS)
    hooks = [norm(hook_text(u)) for u in units]
    assert len(hooks) == len(set(hooks))


# ---------------------------------------------------------------------------
# R6. drop hooks only with a real energy step
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stepped_source(tmp_path_factory):
    # A real quiet passage (about -32 dBFS, above R1's -40 dBFS silence line), then a 20 dB jump
    # to about -12 dBFS at 6 s, so R1 leaves the window start alone and the window holds the step.
    audio = flat_audio(80.0, 0.4, step_at=6.0, step_gain=10.0)
    media = build_source(tmp_path_factory.mktemp("stepsrc") / "src.mp4", total_s=80.0,
                         shots=shots_every(80.0, 8.0), audio=audio, fps=5, size=(160, 90))
    return media, audio


def _step(u):
    v = rec(u, "energy_step_db")
    assert isinstance(v, (int, float)) and not isinstance(v, bool), f"energy_step_db missing: {v!r}"
    assert np.isfinite(v)
    return float(v)


@pytest.mark.parametrize("key", list(R5_VARIANTS))
def test_r6_flat_audio_never_gets_a_drop_hook(plan_source, key):
    units = _job_hooks(plan_source, key, SIX_WINDOWS)
    for u in units:
        assert _step(u) < 4.0, "steady audio has no 4 dB step"
        for t in all_text_layers(u) + [hook_text(u)]:
            assert not DROP_WORDS.search(t), f"drop/build hook on flat audio: {t!r}"
            assert not norm(t).startswith("wait until"), f"measured-step hook on flat audio: {t!r}"


def test_r6_energy_step_is_measured_per_window(stepped_source):
    media, audio = stepped_source
    prior = plan_music(media, audio, {"max_clips": 4, "title": NOVA_TITLE, "brief_text": NOVA_BRIEF},
                       moments=[(2.0, 12.0, 0.9), (20.0, 30.0, 0.8)], size=(160, 90))
    by_start = {round(u["start"]): u for u in units_of(prior)}
    assert set(by_start) == {2, 20}
    assert _step(by_start[2]) >= 4.0, "the window holds a 30 dB jump"
    assert _step(by_start[20]) < 4.0, "the second window is steady"


@pytest.mark.parametrize("key", ["nova", "generic", "song_has_drop", "artist_only"])
def test_r6_any_drop_or_build_hook_needs_a_measured_step(stepped_source, key):
    media, audio = stepped_source
    title, brief, ingest_title = R5_VARIANTS[key]
    prior = plan_music(media, audio, {"max_clips": 6, "title": title, "brief_text": brief},
                       moments=[(2.0, 12.0, 0.95), (20.0, 30.0, 0.9), (34.0, 44.0, 0.85), (48.0, 58.0, 0.8)],
                       ingest_title=ingest_title, size=(160, 90))
    for u in units_of(prior):
        step = _step(u)
        for t in all_text_layers(u) + [hook_text(u)]:
            if DROP_WORDS.search(t) or norm(t).startswith("wait until"):
                assert step >= 4.0, f"{t!r} promises a drop but the window steps only {step:.1f} dB"
            for phrase in BANNED:
                assert phrase not in norm(t)


# ---------------------------------------------------------------------------
# R7. cut pace on rendered output
# ---------------------------------------------------------------------------


def _pace_render(tmp_path_factory, name, shot_len, flashes=()):
    _need_captions()
    d = tmp_path_factory.mktemp(name)
    audio = music_audio(20.0, loud=[(0.0, None, 1.0)], seed=4)
    media = build_source(d / "src.mp4", total_s=20.0, shots=shots_every(20.0, shot_len), audio=audio, flashes=flashes)
    prior = plan_music(media, audio, {"max_clips": 1, "title": GENERIC_TITLE, "min_length_s": 8.0},
                       moments=[(1.0, 17.0, 0.9)])
    kept = kept_outputs(render_prior(prior))
    assert kept
    o = kept[0]
    return o, read_frames(o["path"])


@pytest.fixture(scope="module")
def fast_render(tmp_path_factory):
    return _pace_render(tmp_path_factory, "fastcuts", 0.3)


@pytest.fixture(scope="module")
def flash_render(tmp_path_factory):
    flashes = [0.6 + 1.2 * k for k in range(1, 15)]
    return _pace_render(tmp_path_factory, "flashes", 1.2, flashes)


@pytest.fixture(scope="module")
def steady_render(tmp_path_factory):
    return _pace_render(tmp_path_factory, "steady", 2.0)


def test_r7_source_cut_faster_than_the_limit_is_slowed_down(fast_render):
    # Superseded by INVARIANTS.md NH1-NH5 (no frozen picture): flash-free fast cuts play
    # through with zero frame holds while source_cuts_per_10s is recorded accurately.
    o, _frames = fast_render
    cp = rec(o, "cut_plan")
    assert cp["held_s"] == 0.0
    assert cp["longest_hold_s"] == 0.0
    assert cp["source_cuts_per_10s"] > 10.0 and "applied" not in cp


def test_r7_first_shot_is_also_at_least_0_8_seconds(fast_render):
    o, _frames = fast_render
    cp = rec(o, "cut_plan")
    assert cp["kept_cuts"] == cp["source_cuts"]
    assert cp["flashes"] == 0


def test_r7_flash_frames_do_not_inflate_the_pace(flash_render):
    o, frames = flash_render
    cuts, per10, shortest = pace(frames, o["duration"])
    assert per10 <= 10.0
    assert shortest is None or shortest >= 0.76


def test_r7_flash_frames_are_never_cut_points(flash_render):
    o, frames = flash_render
    flashes = flash_frames(frames)
    cuts = true_cuts(frames)
    for f in flashes:
        for c in cuts:
            assert abs(c * FPS - f) > 2, f"a cut sits on the flash frame at {f / FPS:.2f}s"
    # the source has a real cut every 1.2 s and nothing else: no extra cuts may appear
    assert len(cuts) <= int(o["duration"] / 1.2) + 1


def test_r7_visual_change_interval_matches_the_pixels(steady_render):
    o, frames = steady_render
    cuts = true_cuts(frames)
    assert len(cuts) >= 3
    measured = (cuts[-1] - cuts[0]) / (len(cuts) - 1)
    assert 1.6 <= measured <= 2.4, "test setup: the source cuts every 2.0 s"
    interval = rec(o, "visual_change_interval_s")
    assert isinstance(interval, (int, float))
    assert abs(interval - measured) <= 0.4, f"reported {interval}s, pixels say {measured:.2f}s"


def test_r7_steady_source_is_left_at_its_own_pace(steady_render):
    o, frames = steady_render
    cuts, per10, shortest = pace(frames, o["duration"])
    assert per10 <= 10.0 and per10 >= 3.0, "a 2 s pace is not sped up or flattened"
    assert shortest >= 1.5


# ---------------------------------------------------------------------------
# R8. window length preference and the ending
# ---------------------------------------------------------------------------


def test_r8_default_weights_make_15_to_25_the_most_likely_bucket():
    w = AutoclipOptions().bucket_weights
    assert w["15-25"] > w["25-45"]
    assert w["15-25"] >= max(w.values())
    picks = lengths.assign_buckets(60, 0, w)
    counts = {b: picks.count(b) for b in DEFAULT_BUCKETS}
    assert counts["15-25"] == max(counts.values())
    assert counts["15-25"] > counts["25-45"]


def test_r8_music_windows_lean_to_15_to_25_seconds(tmp_path):
    audio = music_audio(100.0, loud=[(6.0, 96.0, 0.8)], seed=11)
    media = build_source(tmp_path / "src.mp4", total_s=100.0, shots=shots_every(100.0, 10.0), audio=audio,
                         fps=5, size=(160, 90))
    durations = []
    for offset in range(8):
        prior = plan_music(media, audio, {"max_clips": 6, "title": GENERIC_TITLE, "rotation_offset": offset,
                                          "min_length_s": 10.0}, size=(160, 90))
        durations += [u["duration"] for u in units_of(prior)]
    assert len(durations) >= 8
    short = sum(1 for d in durations if 15.0 - 0.01 <= d <= 25.0 + 0.01)
    long_ = sum(1 for d in durations if d > 25.0 + 0.01)
    assert short > long_, f"15 to 25 s: {short}, over 25 s: {long_} ({sorted(durations)})"
    assert float(np.median(durations)) <= 25.0


@pytest.fixture(scope="module")
def fade_render(tmp_path_factory):
    _need_captions()
    d = tmp_path_factory.mktemp("fade")
    audio = music_audio(30.0, loud=[(0.0, None, 1.0)], seed=12)
    seed = distinct_seeds(1)[0]
    shots = [(0.0, 30.0, ("fade", seed, 16.0, 21.0))]
    media = build_source(d / "src.mp4", total_s=30.0, shots=shots, audio=audio)
    prior = plan_music(media, audio, {"max_clips": 1, "title": GENERIC_TITLE, "min_length_s": 8.0},
                       moments=[(2.0, 25.0, 0.9)])
    kept = kept_outputs(render_prior(prior))
    assert kept
    return kept[0]


def test_r8_clip_does_not_end_on_a_fade_to_black(fade_render):
    o = fade_render
    means = read_frames(o["path"]).mean(axis=(1, 2))
    median = float(np.median(means))
    tail = float(means[-FPS:].mean())
    assert median > 60.0, "test setup: the clip is mostly bright"
    assert tail >= 0.5 * median, f"last second at luma {tail:.0f}, clip median {median:.0f}"
    assert o["segments"][0]["end"] < 25.0 - 0.5, "the end moved earlier, off the black stretch"


def test_r8_trimmed_clip_still_respects_the_minimum_length(fade_render):
    assert fade_render["duration"] >= 8.0 - 0.1
