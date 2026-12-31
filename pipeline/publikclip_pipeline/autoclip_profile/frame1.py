"""Frame-1 check (SPEC 3a): reject a clip whose first frame has no face and no motion.

Two frames are decoded with ffmpeg (at t and t + MOTION_DT_S). A face is looked
for with the stock UltraFace detector when its model is available; motion is the
mean absolute luma difference between the two frames. Either one passes the check.
Without a face verdict (no detector, or ffmpeg unusable) the check is skipped
(ok=True, `checked=False`), never guessed.
"""

from __future__ import annotations

import subprocess

MOTION_DT_S = 0.5
MOTION_MIN = 1.5  # mean abs luma diff on a 0..255 scale, 160x90 frames
FACE_W, FACE_H = 320, 240


def _grab(media_path: str, t: float, w: int, h: int, pix_fmt: str) -> bytes | None:
    from ..render import ffmpeg_bin

    try:
        proc = subprocess.run(
            [
                ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", media_path,
                "-frames:v", "1", "-vf", f"scale={w}:{h}", "-pix_fmt", pix_fmt, "-f", "rawvideo", "-",
            ],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    need = w * h * (3 if pix_fmt == "rgb24" else 1)
    return proc.stdout if proc.returncode == 0 and len(proc.stdout) == need else None


def load_face_detector(progress=None):
    """The UltraFace detector, or None when it cannot be loaded (offline first run)."""
    try:
        from ..camera.detect import FaceDetector
        from ..models import registry, specs

        path = registry.ensure(specs.ULTRAFACE, progress or (lambda f, m: None))
        return FaceDetector(str(path))
    except Exception:  # noqa: BLE001 - the face check degrades to motion only
        return None


def mean_abs_diff(a: bytes, b: bytes) -> float:
    """Mean absolute difference of two equal-length byte strings."""
    if not a or len(a) != len(b):
        return 0.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def check_frame1(media_path: str, t: float, detector=None) -> dict:
    """{"checked": bool, "face": bool|None, "motion": float, "ok": bool}."""
    gray0 = _grab(media_path, t, 160, 90, "gray")
    gray1 = _grab(media_path, t + MOTION_DT_S, 160, 90, "gray")
    if gray0 is None:
        return {"checked": False, "face": None, "motion": 0.0, "ok": True}
    motion = mean_abs_diff(gray0, gray1) if gray1 is not None else 0.0
    face: bool | None = None
    if detector is not None:
        rgb = _grab(media_path, t, FACE_W, FACE_H, "rgb24")
        if rgb is not None:
            try:
                import numpy as np

                frame = np.frombuffer(rgb, dtype=np.uint8).reshape(FACE_H, FACE_W, 3)
                face = len(detector.detect(frame)) > 0
            except Exception:  # noqa: BLE001
                face = None
    if face is None:
        # No face verdict: "no face AND no motion" cannot be established, so the
        # check is skipped rather than failing a still talking head.
        return {"checked": False, "face": None, "motion": round(motion, 3), "ok": True}
    return {"checked": True, "face": face, "motion": round(motion, 3), "ok": face or motion >= MOTION_MIN}

META_LEAK_PHRASES: tuple[str, ...] = (
    "source show for this campaign",
    "according to the video",
    "according to the brief",
    "according to the transcript",
    "intended for a",
    "the speaker is",
    "the conversation began",
    "in this clip",
    "this campaign",
    "for this campaign",
    "campaign brief",
)


def contains_meta_leak(text: object) -> bool:
    """True when generated hook/card text leaks LLM prompt instructions or campaign bio prose."""
    if not text:
        return False
    norm = " ".join(str(text).lower().split())
    return any(phrase in norm for phrase in META_LEAK_PHRASES)
