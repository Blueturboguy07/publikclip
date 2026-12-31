"""LR-ASD audio-visual active-speaker detection over ONNX.

Ported from JeremySNR/clip-forge src/main/pipeline/asd.ts (MIT); model from
Junhua-Liao/LR-ASD (MIT, IJCV 2025), ONNX graphs pre-exported by clip-forge
with a parity-proving export script. The model watches each face's mouth
region AND listens to the soundtrack — someone chewing while another person
talks cannot fool it, which is precisely where mouth-motion heuristics die.

Preprocessing geometry is undocumented outside clip-forge's source and wrong
values degrade silently (RESEARCH gap list), so every constant here mirrors
asd.ts exactly: 25 fps, detect stride 2, crop 0.7×max(w,h) shifted down
0.2×, pad 110, 112² grayscale from a 640-wide decode, 13-dim MFCC at 4
audio frames per video frame (python_speech_features — the SAME library the
LR-ASD reference uses, so no MFCC parity risk), multi-duration backend
ensemble over 1–6 s windows, ±2-frame mean smoothing. Logit > 0 = speaking.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field

import numpy as np

from ..render import ffmpeg_bin
from . import lost
from .detect import (
    ASD_SCENE_CUT_THRESHOLD,
    DEFAULT_CONFIDENCE,
    MODEL_H,
    MODEL_W,
    FaceBox,
    FaceDetector,
    frame_difference,
    merge_cuts,
)
from .tracks import FaceTrack, build_face_tracks, crop_face, track_coverage_ratio

ASD_FPS = 25
DETECT_STRIDE = 2
CROP_SIZE = 112
CROP_SIDE_FACTOR = 0.7
CROP_DOWN_SHIFT = 0.2
BACKEND_WINDOWS_SEC = [1, 2, 3, 4, 5, 6]
CROP_PASS_WIDTH = 640
MIN_TRACK_COVERAGE = 0.25
MFCC_COEFFS = 13
UNSURE = 0.25              # a detection from here to the normal limit only helps to follow a head that was lost


@dataclass
class ScoredTrack:
    start: int
    centres: list[float]   # horizontal face centre 0..1 per frame
    centres_y: list[float]
    areas: list[float]
    scores: list[float]    # ASD logits, > 0 = speaking
    x1s: list[float] = field(default_factory=list)
    x2s: list[float] = field(default_factory=list)


@dataclass
class AsdAnalysis:
    tracks: list[ScoredTrack]
    frame_count: int
    scene_cuts: list[int]
    fps: int
    # every detected face, tracked or not: frame -> [x1, y1, x2, y2] in source pixels
    faces: dict[int, list[list[int]]] = field(default_factory=dict)
    # heads the detector lost for a while: (index of the track they belong to, their place; no scores)
    hidden: list[tuple[int, ScoredTrack]] = field(default_factory=list)
    hidden_faces: dict[int, list[list[int]]] = field(default_factory=dict)     # the same, in the form of `faces`
    tilings: dict = field(default_factory=dict)     # first frame of a shot -> tiles.Tiling, for the shots of a video call


READ_LIMIT_S = 300.0       # nothing for so long: the decoder hangs


def _stream_frames(video_path: str, start: float, duration: float, vf: str, pix_fmt: str, frame_bytes: int):
    """Yield raw frames from an ffmpeg decode."""
    proc = subprocess.Popen(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error",
            "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
            "-i", video_path,
            "-vf", vf, "-f", "rawvideo", "-pix_fmt", pix_fmt, "-",
        ],
        stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
    )
    limit = ffmpeg_bin.ReadLimit(proc, READ_LIMIT_S, "Reading the pictures of the source")
    try:
        while True:
            buf = limit.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            yield np.frombuffer(buf, dtype=np.uint8)
    finally:
        limit.close()


def detection_pass(
    video_path: str, start: float, duration: float, detector: FaceDetector, unsure: dict | None = None
) -> tuple[list, list[int], int]:
    """Pass 1: small RGB frames → strided face detections + scene cuts. `unsure` collects the boxes (x1, y1, x2, y2) of
    detections that are too weak to count, by frame."""
    faces_per_frame: list = []
    raw_cuts: list[int] = []
    steps: dict[int, float] = {}       # frame -> difference to the frame before
    recent: dict[int, np.ndarray] = {}  # the last few frames, for the flash check
    flash_cuts: set[int] = set()
    prev: np.ndarray | None = None
    for f, flat in enumerate(
        _stream_frames(
            video_path, start, duration,
            f"fps={ASD_FPS},scale={MODEL_W}:{MODEL_H}", "rgb24", MODEL_W * MODEL_H * 3,
        )
    ):
        frame = flat.reshape(MODEL_H, MODEL_W, 3)
        if prev is not None:
            steps[f] = frame_difference(prev, frame)
            if steps[f] > ASD_SCENE_CUT_THRESHOLD:
                raw_cuts.append(f)
            # A flash (one or two frames that differ from both neighbours while the neighbours
            # match) is never a cut point: drop the cut into it and the cut out of it.
            for length in (1, 2):
                first = f - length
                if (
                    first >= 1 and steps.get(first, 0.0) > ASD_SCENE_CUT_THRESHOLD
                    and steps[f] > ASD_SCENE_CUT_THRESHOLD and first - 1 in recent
                    and frame_difference(recent[first - 1], frame) < ASD_SCENE_CUT_THRESHOLD / 2
                ):
                    flash_cuts.update((first, f))
        if f % DETECT_STRIDE == 0:
            if unsure is None:
                faces_per_frame.append(detector.detect(frame))
            else:
                found = detector.detect(frame, UNSURE)
                faces_per_frame.append([b for b in found if b.score >= DEFAULT_CONFIDENCE])
                unsure[f] = [(b.x1, b.y1, b.x2, b.y2) for b in found if b.score < DEFAULT_CONFIDENCE]
        else:
            faces_per_frame.append(None)
        recent[f] = frame
        recent.pop(f - 4, None)
        prev = frame
    raw_cuts = [c for c in raw_cuts if c not in flash_cuts]
    return faces_per_frame, merge_cuts(raw_cuts, ASD_FPS), len(faces_per_frame)


def exact_cut(video_path: str, t: float) -> float | None:
    """The time of the first frame of the new picture at a cut found near `t`, on the clock of the source. The passes here
    look at 25 frames a second and so know it only to a frame or so. None when no clear cut is there."""
    a = max(0.0, t - 0.2)
    try:
        proc = subprocess.run(
            [ffmpeg_bin.ffmpeg(), "-hide_banner", "-v", "info", "-ss", f"{a:.3f}", "-t", "0.4", "-i", video_path, "-an",
             "-vf", "scale=48:27,format=gray,showinfo", "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    times = [float(m) for m in re.findall(rb"pts_time:\s*(-?[\d.]+)", proc.stderr or b"")]
    raw = np.frombuffer(proc.stdout or b"", dtype=np.uint8)
    n = min(len(times), len(raw) // (48 * 27))
    if n < 3:
        return None
    frames = raw[: n * 48 * 27].reshape(n, -1).astype(np.float32)
    steps = np.abs(np.diff(frames, axis=0)).mean(axis=1)
    k = int(steps.argmax())
    others = np.delete(steps, k)
    return a + times[k + 1] if steps[k] > 3.0 * max(1.0, float(np.median(others))) else None


def crop_pass(
    video_path: str, start: float, duration: float, tracks: list[FaceTrack], src_w: int, src_h: int
) -> list[list[np.ndarray]]:
    """Pass 2: grayscale frames → per-track mouth crops."""
    crop_w = min(CROP_PASS_WIDTH, src_w or CROP_PASS_WIDTH)
    crop_h = max(2, 2 * round((crop_w * (src_h or crop_w)) / max(1, src_w or crop_w) / 2))
    crops: list[list[np.ndarray]] = [[] for _ in tracks]
    for f, flat in enumerate(
        _stream_frames(
            video_path, start, duration,
            f"fps={ASD_FPS},scale={crop_w}:{crop_h}", "gray", crop_w * crop_h,
        )
    ):
        frame = flat.reshape(crop_h, crop_w)
        for t, track in enumerate(tracks):
            i = f - track.start
            if i < 0 or i >= len(track.boxes):
                continue
            box = track.boxes[i]
            w = (box.x2 - box.x1) * crop_w
            h = (box.y2 - box.y1) * crop_h
            size = max(w, h)
            cx = box.cx * crop_w
            cy = box.cy * crop_h + CROP_DOWN_SHIFT * size
            crops[t].append(crop_face(frame, cx, cy, max(4.0, size * CROP_SIDE_FACTOR), CROP_SIZE))
    return crops


def extract_mfcc(video_path: str, start: float, duration: float) -> np.ndarray | None:
    """13-dim MFCC of the clip audio — python_speech_features, the exact
    library the LR-ASD reference implementation uses."""
    from python_speech_features import mfcc as psf_mfcc

    proc = ffmpeg_bin.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error",
            "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
            "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ],
        600, "Reading the sound of the source", capture_output=True,
    )
    pcm = np.frombuffer(proc.stdout, dtype=np.int16)
    if len(pcm) < 1600:  # under 100 ms
        return None
    return psf_mfcc(pcm, 16000, numcep=MFCC_COEFFS, winlen=0.025, winstep=0.010).astype(np.float32)


def _mfcc_slice(mfcc: np.ndarray, start_frame: int, frames: int) -> np.ndarray:
    """4 audio rows per video frame, repeating the last row past the end."""
    need = frames * 4
    idx = np.minimum(len(mfcc) - 1, start_frame * 4 + np.arange(need))
    return mfcc[idx]


def _smooth_scores(scores: np.ndarray) -> list[float]:
    """Mean over ±2 frames, as in the reference visualization."""
    out = []
    for i in range(len(scores)):
        lo, hi = max(0, i - 2), min(len(scores), i + 3)
        out.append(float(np.mean(scores[lo:hi])))
    return out


class AsdModel:
    def __init__(self, frontend_path: str, backend_path: str):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.frontend = ort.InferenceSession(frontend_path, opts, providers=["CPUExecutionProvider"])
        self.backend = ort.InferenceSession(backend_path, opts, providers=["CPUExecutionProvider"])

    def score_track(self, crops: list[np.ndarray], mfcc: np.ndarray | None, track_start: int) -> list[float]:
        frames = len(crops)
        video = np.stack(crops).astype(np.float32)[np.newaxis]  # [1, frames, 112, 112]
        audio = (
            _mfcc_slice(mfcc, track_start, frames)[np.newaxis]
            if mfcc is not None
            else np.zeros((1, frames * 4, MFCC_COEFFS), dtype=np.float32)
        )
        embed_a, embed_v = self.frontend.run(
            ["embedA", "embedV"], {"audio": audio.astype(np.float32), "video": video}
        )

        if mfcc is None:
            _, scores_v = self.backend.run(
                ["scoresAV", "scoresV"], {"embedA": embed_a, "embedV": embed_v}
            )
            return _smooth_scores(np.asarray(scores_v))

        total = np.zeros(frames, dtype=np.float64)
        passes = 0
        for seconds in BACKEND_WINDOWS_SEC:
            window = seconds * ASD_FPS
            for start in range(0, frames, window):
                length = min(window, frames - start)
                scores_av, _ = self.backend.run(
                    ["scoresAV", "scoresV"],
                    {
                        "embedA": embed_a[:, start : start + length],
                        "embedV": embed_v[:, start : start + length],
                    },
                )
                total[start : start + length] += np.asarray(scores_av).reshape(-1)[:length]
            passes += 1
            if window >= frames:
                break
        return _smooth_scores(total / passes)


def analyze_clip(
    video_path: str,
    start: float,
    end: float,
    detector: FaceDetector,
    model: AsdModel,
    src_w: int,
    src_h: int,
) -> AsdAnalysis:
    duration = max(0.1, end - start)
    unsure: dict[int, list] = {}
    faces_per_frame, scene_cuts, frame_count = detection_pass(video_path, start, duration, detector, unsure)
    if frame_count == 0:
        return AsdAnalysis([], 0, [], ASD_FPS)
    faces = {
        f: [[round(b.x1 * src_w), round(b.y1 * src_h), round(b.x2 * src_w), round(b.y2 * src_h)] for b in found]
        for f, found in enumerate(faces_per_frame) if found
    }
    tracks = build_face_tracks(faces_per_frame, scene_cuts, ASD_FPS)
    if not tracks or track_coverage_ratio(tracks, frame_count) < MIN_TRACK_COVERAGE:
        return AsdAnalysis([], frame_count, scene_cuts, ASD_FPS, faces)

    crops = crop_pass(video_path, start, duration, tracks, src_w, src_h)
    mfcc = extract_mfcc(video_path, start, duration)
    scored: list[ScoredTrack] = []
    for t, track in enumerate(tracks):
        frames = min(len(track.boxes), len(crops[t]))
        if frames < 2:
            continue
        scores = model.score_track(crops[t][:frames], mfcc, track.start)
        scored.append(
            ScoredTrack(
                start=track.start,
                centres=[b.cx for b in track.boxes[:frames]],
                centres_y=[b.cy for b in track.boxes[:frames]],
                areas=[b.area for b in track.boxes[:frames]],
                scores=scores,
                x1s=[b.x1 for b in track.boxes[:frames]],
                x2s=[b.x2 for b in track.boxes[:frames]],
            )
        )
    out = AsdAnalysis(scored, frame_count, scene_cuts, ASD_FPS, faces)
    _add_hidden(out, video_path, start, unsure, src_w, src_h)
    return out


@dataclass
class _Boxes:
    start: int
    boxes: list[FaceBox]


def _add_hidden(analysis: AsdAnalysis, video_path: str, start: float, unsure: dict, src_w: int, src_h: int) -> None:
    """Follow the heads that the detector lost, so that the camera knows where the person went (HS10)."""
    def boxes_of(t: ScoredTrack) -> list[FaceBox]:
        out = []
        for cx, cy, area, x1, x2 in zip(t.centres, t.centres_y, t.areas, t.x1s, t.x2s):
            half = area / max(x2 - x1, 1e-6) / 2
            out.append(FaceBox(x1, cy - half, x2, cy + half, 1.0))
        return out

    n = analysis.frame_count
    cuts = [0, *(c for c in analysis.scene_cuts if 0 < c < n), n]
    gaps = lost.find_gaps([_Boxes(t.start, boxes_of(t)) for t in analysis.tracks], list(zip(cuts, cuts[1:])), analysis.fps)
    height = max(2, 2 * round(lost.WIDTH * src_h / max(1, src_w) / 2))

    def read(first: int, last: int) -> list[np.ndarray]:
        flat = _stream_frames(video_path, start + first / ASD_FPS, (last - first + 1) / ASD_FPS,
                              f"fps={ASD_FPS},scale={lost.WIDTH}:{height}", "gray", lost.WIDTH * height)
        return [np.array(x).reshape(height, lost.WIDTH) for x in flat][: last - first + 1]

    for ti, first, boxes in lost.lost_heads(gaps, unsure, n, read):
        found = [FaceBox(*b, 0.0) for b in boxes]
        analysis.hidden.append((ti, ScoredTrack(
            start=first, centres=[b.cx for b in found], centres_y=[b.cy for b in found], areas=[b.area for b in found],
            scores=[-1.0] * len(found), x1s=[b.x1 for b in found], x2s=[b.x2 for b in found])))
        for k, b in enumerate(found):
            analysis.hidden_faces.setdefault(first + k, []).append(
                [round(b.x1 * src_w), round(b.y1 * src_h), round(b.x2 * src_w), round(b.y2 * src_h)])
