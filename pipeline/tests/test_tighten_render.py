"""End-to-end render tests for Section 4: tightened spoken clips with real ffmpeg.

Written from ROUND-SPEC.md only. Skipped cleanly when ffmpeg lacks the subtitles filter.
"""

from __future__ import annotations

import copy
import importlib
import json
import os
import re
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.render.stage import RenderStage
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_stage import (
    BRIEF_TEXT,
    _clean_four_sentences,
    _FakeSpokenClient,
    _score_clip,
    build_curves,
)


SR = 16000
FPS = 25
SRC_W, SRC_H = 1280, 720
LEVELS = np.array([48, 108, 168, 228], dtype=np.uint8)


def _need_ffmpeg() -> None:
    try:
        ffmpeg_bin.ffmpeg()
    except Exception:  # noqa: BLE001
        pytest.skip("no ffmpeg available")


def _need_captions() -> None:
    _need_ffmpeg()
    if not ffmpeg_bin.supports_captions():
        pytest.skip("needs an ffmpeg with the subtitles filter (PUBLIKCLIP_FFMPEG=...)")


# ---------------------------------------------------------------------------
# Synthetic colour-clock + tone-burst media builders and decoders
# ---------------------------------------------------------------------------


def sec_to_rgb(sec: int) -> tuple[int, int, int]:
    """Unique non-dark RGB triple for each integer source second 0..63."""
    return (
        int(LEVELS[sec & 3]),
        int(LEVELS[(sec >> 2) & 3]),
        int(LEVELS[(sec >> 4) & 3]),
    )


def rgb_to_sec(rgb: np.ndarray) -> int:
    """Decode integer source second from spatial median RGB."""
    d0 = int(np.argmin(np.abs(LEVELS.astype(int) - int(round(float(rgb[0]))))))
    d1 = int(np.argmin(np.abs(LEVELS.astype(int) - int(round(float(rgb[1]))))))
    d2 = int(np.argmin(np.abs(LEVELS.astype(int) - int(round(float(rgb[2]))))))
    return d0 | (d1 << 2) | (d2 << 4)


def _span_words(tokens: list[str], start: float, end: float, gap: float = 0.05) -> list[dict]:
    n = len(tokens)
    dur = (end - start - gap * (n - 1)) / n
    assert dur >= 0.18
    out: list[dict] = []
    t = start
    for i, tok in enumerate(tokens):
        ws = start if i == 0 else round(t, 4)
        we = end if i == n - 1 else round(t + dur, 4)
        out.append({"word": tok, "start": ws, "end": we, "_seg": 0})
        t += dur + gap
    return out


def _tightened_words() -> list[dict]:
    """Spoken transcript on [2.00, 25.75] with two silent pauses:
    - p1: [4.88, 7.12] (2.24 s -> cut [5.00, 7.00], removes exact 2.00 s; mid-chunk between
      'Locked' and 'inside' with no terminal punctuation).
    - p2: [12.88, 14.62] (1.74 s -> cut [13.00, 14.50], removes exact 1.50 s).
    """
    w_s0 = _span_words(
        ["Nobody", "guessed", "the", "final", "prize", "of", "ten", "thousand", "dollars!"],
        2.00,
        4.50,
    )
    w_chunk_pre = [{"word": "Locked", "start": 4.58, "end": 4.88, "_seg": 0}]
    # p1: 4.88 -> 7.12 (2.24 s)
    w_chunk_post = [
        {"word": "inside", "start": 7.12, "end": 7.42, "_seg": 0},
        {"word": "box", "start": 7.47, "end": 7.77, "_seg": 0},
        {"word": "seven.", "start": 7.82, "end": 8.12, "_seg": 0},
    ]
    w_s2 = _span_words(
        ["Pick", "one", "single", "number", "right", "now", "before", "the", "studio", "buzzer", "stops", "for", "good."],
        8.22,
        12.88,
    )
    # p2: 12.88 -> 14.62 (1.74 s)
    w_s3 = _span_words(
        ["Every", "contestant", "thought", "that", "wooden", "crate", "was", "completely", "empty", "until", "tonight."],
        14.62,
        19.80,
    )
    w_s4 = _span_words(
        ["She", "drove", "straight", "off", "the", "main", "stage", "with", "every", "single", "bonus", "prize", "today!"],
        19.90,
        25.75,
    )
    return w_s0 + w_chunk_pre + w_chunk_post + w_s2 + w_s3 + w_s4


def _make_synthetic_media(dest: Path, words: list[dict], duration_s: int = 30) -> Path:
    """Create a synthetic MP4 with tone bursts on words, digital silence in gaps,
    a unique RGB background colour per integer second, and a left/right crop marker band."""
    n_samples = duration_s * SR
    audio = np.zeros(n_samples, dtype=np.float64)
    ramp = max(1, int(0.005 * SR))
    for idx, w in enumerate(words):
        a = max(0, int(round(float(w["start"]) * SR)))
        b = min(n_samples, int(round(float(w["end"]) * SR)))
        if b <= a:
            continue
        freq = 440.0 + (idx % 5) * 55.0
        t = np.arange(b - a, dtype=np.float64) / SR
        burst = 0.35 * np.sin(2.0 * np.pi * freq * t)
        if b - a > 2 * ramp:
            env = np.ones(b - a, dtype=np.float64)
            env[:ramp] = np.linspace(0.0, 1.0, ramp)
            env[-ramp:] = np.linspace(1.0, 0.0, ramp)
            burst *= env
        audio[a:b] = burst

    wav_path = dest.parent / f"{dest.stem}.wav"
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())

    err_path = dest.parent / f"{dest.stem}.err"
    with err_path.open("w") as err_f:
        proc = subprocess.Popen(
            [
                ffmpeg_bin.ffmpeg(),
                "-v", "error",
                "-y",
                "-f", "rawvideo",
                "-pix_fmt", "rgb24",
                "-s", f"{SRC_W}x{SRC_H}",
                "-r", str(FPS),
                "-i", "-",
                "-i", str(wav_path),
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "16",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(dest),
            ],
            stdin=subprocess.PIPE,
            stderr=err_f,
        )
        assert proc.stdin is not None
        for sec in range(duration_s):
            base = np.empty((SRC_H, SRC_W, 3), dtype=np.uint8)
            base[:] = sec_to_rgb(sec)
            # Thin horizontal marker band at vertical centre: cyan on left half, magenta on right half.
            base[348:372, : SRC_W // 2] = (20, 235, 235)
            base[348:372, SRC_W // 2 :] = (235, 20, 235)
            raw = base.tobytes()
            for _ in range(FPS):
                proc.stdin.write(raw)
        proc.stdin.close()
        rc = proc.wait(timeout=300)
    assert rc == 0, err_path.read_text()[-400:]
    return dest


def _decode_rgb_frames(video: Path, w: int = 108, h: int = 192) -> np.ndarray:
    proc = subprocess.run(
        [
            ffmpeg_bin.ffmpeg(),
            "-v", "error",
            "-i", str(video),
            "-vf", f"fps={FPS},scale={w}:{h}:flags=area",
            "-pix_fmt", "rgb24",
            "-f", "rawvideo",
            "-",
        ],
        capture_output=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-300:]
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(-1, h, w, 3)


def _decode_audio(video: Path) -> np.ndarray:
    proc = subprocess.run(
        [
            ffmpeg_bin.ffmpeg(),
            "-v", "error",
            "-i", str(video),
            "-vn",
            "-ac", "1",
            "-ar", str(SR),
            "-f", "s16le",
            "-",
        ],
        capture_output=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-300:]
    return np.frombuffer(proc.stdout, dtype="<i2").astype(np.float64) / 32768.0


def _parse_ass_time(ts: str) -> float:
    parts = ts.strip().split(":")
    return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])


class _FixedStage(queue.Stage):
    schema_version = 1

    def __init__(self, name: str, data: dict):
        self.name = name
        self._data = data

    def run(self, _ctx):
        return self._data


class _WindowCameraStage(queue.Stage):
    """Builds a trajectory over the unit's full source window, switching crop from left (x=80)
    to right (x=780) at 8.0 s into the source window (t_src = start + 8.0)."""

    name = "camera"
    schema_version = 1

    def __init__(self, *, shift_after_s: float | None = 8.0):
        self.shift_after_s = shift_after_s

    def run(self, ctx):
        plan = ctx.prior["autoclip"]
        probe = ctx.prior["ingest"]["probe"]
        sw, sh = probe["width"], probe["height"]
        crop_w = sh * 9 / 16
        trajs: dict[str, str] = {}
        for i in plan["order"]:
            u = plan["units"][str(i)]
            span = float(u["segments"][0]["end"]) - float(u["segments"][0]["start"])
            n = int(span * FPS) + FPS * 2
            if self.shift_after_s is None:
                frames = [[(sw - crop_w) / 2, 0.0, crop_w, float(sh)]] * n
                cuts: list[int] = []
            else:
                split = min(n, int(round(self.shift_after_s * FPS)))
                frames = (
                    [[80.0, 0.0, crop_w, float(sh)]] * split
                    + [[780.0, 0.0, crop_w, float(sh)]] * (n - split)
                )
                cuts = [split]
            tp = ctx.job_dir / f"traj_{i}.json"
            tp.write_text(json.dumps({"fps": FPS, "frames": frames, "cuts": cuts, "punches": []}))
            trajs[str(i)] = str(tp)
        return {"trajectories": trajs}


def _run_full_autoclip_render(
    work_dir: Path,
    media: Path,
    words: list[dict],
    clips: list[dict],
    *,
    autoclip_opts: dict,
    duration_s: float = 30.0,
    shift_crop_after_s: float | None = 8.0,
) -> dict:
    work_dir.mkdir(parents=True, exist_ok=True)
    home = work_dir / "home"
    mp = pytest.MonkeyPatch()
    mp.setenv("PUBLIKCLIP_HOME", str(home))
    mp.setattr(llm_mod, "make_client", lambda *a, **k: _FakeSpokenClient())
    mp.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    try:
        curves = work_dir / "curves.json"
        curves.write_text(json.dumps(build_curves(words, duration_s)))
        opts = {
            "min_length_s": 10.0,
            "max_clips": 1,
            "two_layer_share": 0.0,
            "length_bucket": "15-25",
            "caption_presets": ["beast", "hormozi", "karaoke-pop"],
            "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
            **autoclip_opts,
        }
        settings = config.Settings(profile="autoclip", autoclip=opts)
        job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
        word_end = float(words[-1]["end"])
        stages = [
            _FixedStage(
                "ingest",
                {
                    "media_path": str(media),
                    "title": "Game Show Live",
                    "probe": {"duration_sec": duration_s, "width": SRC_W, "height": SRC_H},
                },
            ),
            _FixedStage(
                "asr",
                {
                    "mode": "speech",
                    "segments": [{"start": 0.0, "end": word_end, "words": words}],
                    "word_count": len(words),
                },
            ),
            _FixedStage(
                "diarize",
                {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
            ),
            _FixedStage("events", {"timeline": [], "curves_path": str(curves)}),
            _FixedStage(
                "candidates",
                {
                    "candidates": [
                        {"start": c["start"], "end": c["end"], "curve_score": 0.85, "channel_scores": {}}
                        for c in clips
                    ]
                },
            ),
            _FixedStage("score", {"clips": clips}),
            AutoclipStage(),
            _WindowCameraStage(shift_after_s=shift_crop_after_s),
            RenderStage(),
        ]
        stage_results = queue.run_stages(job, stages, lambda *_a: None)
        render_disk = json.loads((job.dir / "render.json").read_text())
        autoclip_data = stage_results["autoclip"]
        unit = autoclip_data["units"][str(autoclip_data["order"][0])]
        outputs = [o for o in render_disk["data"]["outputs"] if not o.get("excluded")]
        assert len(outputs) == 1, render_disk
        return {
            "job": job,
            "words": words,
            "unit": unit,
            "output": outputs[0],
            "render_json": render_disk,
            "video": Path(outputs[0]["path"]),
            "ass": Path(outputs[0]["ass"]),
        }
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def tightened_render_bundle(tmp_path_factory):
    _need_captions()
    root = tmp_path_factory.mktemp("tighten_render")
    words = _tightened_words()
    media = _make_synthetic_media(root / "synthetic_source.mp4", words, duration_s=30)
    bundle = _run_full_autoclip_render(
        root / "job_tight",
        media,
        words,
        [_score_clip(2.00, 26.00)],
        autoclip_opts={"tighten": True},
        duration_s=30.0,
        shift_crop_after_s=8.0,
    )
    bundle["frames"] = _decode_rgb_frames(bundle["video"])
    bundle["audio"] = _decode_audio(bundle["video"])
    return bundle


# ---------------------------------------------------------------------------
# Section 4 tests
# ---------------------------------------------------------------------------


def test_tightened_render_output_duration(tightened_render_bundle):
    unit = tightened_render_bundle["unit"]
    output = tightened_render_bundle["output"]
    video = tightened_render_bundle["video"]
    frames = tightened_render_bundle["frames"]

    tight = unit["tightening"]
    cuts_n = tight["cuts_n"]
    assert cuts_n == 2
    # Raw window is ~24.1 s; tightened duration removes 2.00 + 1.50 = 3.50 s -> ~20.6 s.
    assert tight["removed_s"] == pytest.approx(3.50, abs=0.05)

    # Output duration equals tightening.duration within one video frame per join.
    tol = max(1, cuts_n) * (1.0 / FPS) + 0.04
    check = renderer.verify_output(video, tight["duration"])
    assert check["ok"], check
    assert abs(check["duration"] - tight["duration"]) <= tol
    decoded_dur = len(frames) / FPS
    assert abs(decoded_dur - tight["duration"]) <= tol
    assert abs(output["duration"] - tight["duration"]) <= tol


def test_tightened_render_audio_energy_has_no_gap_over_03s_at_cuts(tightened_render_bundle):
    tighten = importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")
    words = tightened_render_bundle["words"]
    unit = tightened_render_bundle["unit"]
    audio = tightened_render_bundle["audio"]

    pauses = tighten.find_pauses(words, unit["start"], unit["end"])
    plan = tighten.plan_cuts(pauses, unit["start"], unit["end"])
    remapped = tighten.remap_words(words, plan)

    first_t = remapped[0]["start"]
    last_t = remapped[-1]["end"]
    win = int(0.025 * SR)  # 25 ms RMS analysis windows
    a_idx = max(0, int(first_t * SR) // win)
    b_idx = min(len(audio) // win, int(last_t * SR) // win)

    rms_vals = np.array([
        float(np.sqrt(np.mean(audio[k * win : (k + 1) * win] ** 2)))
        for k in range(a_idx, b_idx)
    ])
    # Active tone bursts are loud; silent frames sit >30 dB below speech peak.
    thr = max(1e-3, float(np.percentile(rms_vals, 85)) * 0.05)

    longest_silent_bins = 0
    cur_bins = 0
    for r in rms_vals:
        if r < thr:
            cur_bins += 1
            longest_silent_bins = max(longest_silent_bins, cur_bins)
        else:
            cur_bins = 0
    longest_gap_s = longest_silent_bins * 0.025
    # Source had 2.24 s and 1.74 s silent gaps; after tightening (0.24 s + 30 ms join fades)
    # no gap in the active speech span exceeds ~0.32 s.
    assert longest_gap_s <= 0.33, f"unexpected silent gap {longest_gap_s:.3f}s in tightened audio"


def test_tightened_render_frame_after_cut_shows_shifted_source_time_and_crop_follows(
    tightened_render_bundle,
):
    frames = tightened_render_bundle["frames"]

    def decoded_sec_at(t_out: float) -> int:
        idx = int(round(t_out * FPS))
        med = np.median(frames[idx].reshape(-1, 3), axis=0)
        return rgb_to_sec(med)

    # Clip starts at source 2.00 s:
    # - Before cut 1 (t_out = 1.50 s -> t_src = 3.50 s): source second 3.
    assert decoded_sec_at(1.50) == 3

    # Cut 1 removes [5.00, 7.00] (exact 2.00 s) at cut point t_out = 3.00 s:
    # - At t_out = 3.50 s, untightened would be source 5.50 s (sec 5), tightened is 7.50 s (sec 7)!
    assert decoded_sec_at(3.50) == 7
    assert decoded_sec_at(5.50) == 9

    # Cut 2 removes [13.00, 14.50] (exact 1.50 s) at cut point t_out = 9.00 s (cumulative 3.50 s):
    # - At t_out = 9.80 s, untightened would be 11.80 s (sec 11), tightened is 15.30 s (sec 15)!
    assert decoded_sec_at(9.80) == 15

    # Speaker crop switched from left (cyan band: B > R + 80) to right (magenta band: R > G + 80)
    # at source offset 8.0 s (t_src = 10.0 s -> t_out = 6.0 s after cut 1's 2.0 s removal),
    # and did NOT reset to left at cut 2.
    band_before = frames[int(round(4.50 * FPS)), 94:98, 30:78].mean(axis=(0, 1))
    band_after_shift = frames[int(round(6.80 * FPS)), 94:98, 30:78].mean(axis=(0, 1))
    band_after_cut2 = frames[int(round(9.80 * FPS)), 94:98, 30:78].mean(axis=(0, 1))
    assert band_before[1] > band_before[0] + 60       # cyan (G high, R low)
    assert band_after_shift[0] > band_after_shift[1] + 60  # magenta (R high, G low)
    assert band_after_cut2[0] > band_after_cut2[1] + 60   # still magenta after cut 2


def test_tightened_render_captions_match_remapped_words_and_do_not_split_at_cut(
    tightened_render_bundle,
):
    tighten = importlib.import_module("publikclip_pipeline.autoclip_profile.tighten")
    words = tightened_render_bundle["words"]
    unit = tightened_render_bundle["unit"]
    ass_path = tightened_render_bundle["ass"]
    audio = tightened_render_bundle["audio"]

    pauses = tighten.find_pauses(words, unit["start"], unit["end"])
    plan = tighten.plan_cuts(pauses, unit["start"], unit["end"])
    remapped = tighten.remap_words(words, plan)

    # HS12: speech captions emit one grouped Dialogue: 0 event per chunk (1-3 words),
    # built once over output-time words.
    doc = ass_path.read_text(encoding="utf-8")
    dlines = [l for l in doc.splitlines() if l.startswith("Dialogue: 0,")]
    assert dlines, "expected speech caption Dialogue: 0 lines"
    expected_tokens = [w["word"].upper().strip(".,!?") for w in remapped]
    seen_tokens: list[str] = []
    cursor = 0
    w9_line = w10_line = None
    for line in dlines:
        clean_line = re.sub(r"\{[^}]*\}", "", line)
        fields = clean_line.split(",", 9)
        cap_start = _parse_ass_time(fields[1])
        cap_end = _parse_ass_time(fields[2])
        cap_text = fields[-1].strip()
        chunk_tokens = [tok.upper().strip(".,!?") for tok in cap_text.split() if tok.strip(".,!?")]
        assert chunk_tokens, f"empty caption chunk in {line!r}"
        first_rw = remapped[cursor]
        # Caption chunk start matches its first remapped word start within 60 ms (0.06 s).
        assert abs(cap_start - first_rw["start"]) <= 0.06, (cursor, first_rw["word"], cap_start, first_rw["start"])
        assert cap_end > cap_start
        if cursor <= 9 < cursor + len(chunk_tokens):
            w9_line = line
        if cursor <= 10 < cursor + len(chunk_tokens):
            w10_line = line
        seen_tokens.extend(chunk_tokens)
        cursor += len(chunk_tokens)
    assert seen_tokens == expected_tokens

    for k, rw in enumerate(remapped):
        # Audio at the word's remapped midpoint has tone-burst energy (aligned within 60 ms).
        mid = 0.5 * (rw["start"] + rw["end"])
        lo = max(0, int((mid - 0.06) * SR))
        hi = min(len(audio), int((mid + 0.06) * SR))
        word_rms = float(np.sqrt(np.mean(audio[lo:hi] ** 2)))
        assert word_rms > 0.01, f"missing audio energy at remapped word {k} ({rw['word']}) around {mid:.2f}s"

    # Cut 1 sits between word 9 ("Locked") and word 10 ("inside") with no punctuation:
    # captions were built once over output-time words (HS12), so both stay in one chunk.
    assert w9_line is not None and w9_line == w10_line
    assert "LOCKED" in w9_line.upper() and "INSIDE" in w9_line.upper()


def test_tightened_render_json_records_keep_ranges_tightening_and_evidence(
    tightened_render_bundle,
):
    unit = tightened_render_bundle["unit"]
    output = tightened_render_bundle["output"]
    render_json = tightened_render_bundle["render_json"]

    disk_out = render_json["data"]["outputs"][0]
    assert disk_out == output

    assert "keep_ranges" in output
    assert "tightening" in output
    assert output["keep_ranges"] == unit["keep_ranges"]
    assert output["tightening"] == unit["tightening"]
    assert output["tightening"]["cuts_n"] == 2

    ev = output["evidence"]
    assert "source_start_end" in ev
    assert "keep_ranges" in ev
    assert ev["keep_ranges"] == unit["keep_ranges"]

    # Overlay and card timings are in output time (within tightened duration).
    if output.get("hook_overlay"):
        assert 0.0 <= output["hook_overlay"]["start"] < output["hook_overlay"]["end"] <= output["duration"] + 0.1
    if output.get("context_card"):
        assert 0.0 <= output["context_card"]["start"] < output["context_card"]["end"] <= output["duration"] + 0.1


def _path_spellings(path: Path) -> list[str]:
    """Every spelling a directory can take inside an ffmpeg argument: as given and resolved
    (macOS /var vs /private/var, Windows 8.3 short names), native and forward slash form,
    and the ffmpeg filter escaped form (drive colon written as backslash colon)."""
    spellings: set[str] = set()
    for candidate in (Path(path), Path(os.path.realpath(path))):
        native = str(candidate)
        posix = candidate.as_posix()
        for form in (native, posix):
            spellings.add(form)
            spellings.add(form.replace(":", "\\:"))
    spellings.discard("")
    # Longest first so a parent directory never eats part of a longer spelling.
    return sorted(spellings, key=len, reverse=True)


def _dir_placeholder_pattern(paths: list[Path]) -> re.Pattern[str]:
    spellings: list[str] = []
    for p in paths:
        spellings.extend(_path_spellings(p))
    spellings = sorted(set(spellings), key=len, reverse=True)
    # Windows paths are case insensitive; os.path.normcase tells us which rule applies here.
    flags = re.IGNORECASE if os.path.normcase("A") == os.path.normcase("a") else 0
    return re.compile("|".join(re.escape(x) for x in spellings), flags)


def _normalise_ffmpeg_args(
    commands: list[list[str]], job_dirs: list[Path], run_dirs: list[Path]
) -> list[list[str]]:
    """Replace the per-run directories (job dir first, then the whole run dir, for every run
    being compared) with fixed placeholders. Nothing else in an argument is touched, so any real
    difference in ffmpeg arguments still shows."""
    job_re = _dir_placeholder_pattern(job_dirs)
    run_re = _dir_placeholder_pattern(run_dirs)

    def norm(arg: str) -> str:
        return run_re.sub("<RUN_DIR>", job_re.sub("<JOB_DIR>", arg))

    out: list[list[str]] = []
    for cmd in commands:
        # The ffmpeg binary is resolved once per process and cached, so its location can sit in
        # another test's home directory. Keep only its normalised file name (ffmpeg vs ffmpeg.exe).
        exe = os.path.normcase(Path(cmd[0]).name)
        out.append([exe] + [norm(tok) for tok in cmd[1:]])
    return out


def test_unit_without_cuts_keeps_old_ffmpeg_arguments(tmp_path):
    _need_captions()
    words, end_t = _clean_four_sentences(2.0)
    media = _make_synthetic_media(tmp_path / "clean_source.mp4", words, duration_s=24)
    clips = [_score_clip(2.0, round(end_t + 0.2, 4))]

    real_run = subprocess.run

    def run_and_capture(tag: str, tighten_flag: bool) -> tuple[dict, list[list[str]]]:
        captured: list[list[str]] = []
        mp = pytest.MonkeyPatch()

        def spy_run(cmd, *a, **kw):
            if (
                isinstance(cmd, (list, tuple))
                and cmd
                and "ffmpeg" in Path(str(cmd[0])).name.lower()
                and str(cmd[-1]).endswith(".mp4")
            ):
                captured.append([str(x) for x in cmd])
            return real_run(cmd, *a, **kw)

        mp.setattr(subprocess, "run", spy_run)
        try:
            bundle = _run_full_autoclip_render(
                tmp_path / tag,
                media,
                copy.deepcopy(words),
                copy.deepcopy(clips),
                autoclip_opts={"tighten": tighten_flag, "min_length_s": 8.0},
                duration_s=24.0,
                shift_crop_after_s=None,
            )
        finally:
            mp.undo()

        return bundle, captured

    bundle_off, raw_off = run_and_capture("clean_off", False)
    bundle_on, raw_on = run_and_capture("clean_on", True)

    # The two runs live in differently named directories, and the ffmpeg binary path is resolved
    # once per process (it can point into the first run's home), so both runs' directories are
    # replaced by the same placeholders in both command lists.
    # The job dir is rebuilt from the run dir and job id, because Job.dir follows the current
    # PUBLIKCLIP_HOME, which the render helper has already restored by now.
    run_dirs = [tmp_path / "clean_off", tmp_path / "clean_on"]
    job_dirs = [
        run_dirs[0] / "home" / "jobs" / bundle_off["job"].id,
        run_dirs[1] / "home" / "jobs" / bundle_on["job"].id,
    ]
    cmds_off = _normalise_ffmpeg_args(raw_off, job_dirs, run_dirs)
    cmds_on = _normalise_ffmpeg_args(raw_on, job_dirs, run_dirs)

    assert bundle_on["unit"]["tightening"]["cuts_n"] == 0
    assert len(bundle_on["unit"]["keep_ranges"]) == 1
    assert cmds_off, "expected at least one clip-rendering ffmpeg call"
    assert cmds_on == cmds_off
