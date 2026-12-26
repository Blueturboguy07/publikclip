"""Perceptual hash per rendered clip (SPEC 3e).

Difference hash (dHash, 64 bit) of the frames at 25, 50 and 75 percent of the
clip, grabbed with ffmpeg as 9x8 luma and compared horizontally. The hex form
(16 chars, row major, most significant bit first) is the same layout as
imagehash.dhash(hash_size=8), so `imagehash.hex_to_hash` reads it. The clip's
`phash` is the middle frame; `frames` holds all three. Two clips match when the
Hamming distance of the middle hash is at most `max_distance` (default 10 of 64).
No new dependency: pure python on ffmpeg's raw output.
"""

from __future__ import annotations

import subprocess

HASH_W, HASH_H = 9, 8
DEFAULT_MAX_DISTANCE = 10
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def dhash_from_luma(buf: bytes) -> str:
    """16-hex dHash of a 9x8 luma buffer (72 bytes)."""
    if len(buf) != HASH_W * HASH_H:
        raise ValueError("expected a 9x8 luma buffer")
    bits = 0
    for row in range(HASH_H):
        base = row * HASH_W
        for col in range(HASH_W - 1):
            bits = (bits << 1) | (1 if buf[base + col + 1] > buf[base + col] else 0)
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    """Bit distance between two equal-length hex hashes (64 when empty, mismatched, or malformed)."""
    if len(a) != len(b) or not a or not (_HEX_CHARS.issuperset(a) and _HEX_CHARS.issuperset(b)):
        return 64
    return min(64, bin(int(a, 16) ^ int(b, 16)).count("1"))


def is_duplicate(h: str, known: list[str], max_distance: int = DEFAULT_MAX_DISTANCE) -> str | None:
    """The first known hash within `max_distance` of `h`, else None."""
    for k in known:
        if hamming(h, k) <= max_distance:
            return k
    return None


def _grab_luma(video_path: str, t: float) -> bytes | None:
    from ..render import ffmpeg_bin

    try:
        proc = subprocess.run(
            [
                ffmpeg_bin.ffmpeg(), "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", video_path,
                "-frames:v", "1", "-vf", f"scale={HASH_W}:{HASH_H}:flags=area", "-pix_fmt", "gray", "-f", "rawvideo", "-",
            ],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 and len(proc.stdout) == HASH_W * HASH_H else None


def clip_phash(video_path: str, duration: float) -> dict | None:
    """{"phash": mid-frame hash, "frames": [h25, h50, h75]} or None if ffmpeg failed."""
    frames: list[str] = []
    for frac in (0.25, 0.5, 0.75):
        buf = _grab_luma(video_path, duration * frac)
        if buf is None:
            return None
        frames.append(dhash_from_luma(buf))
    return {"phash": frames[1], "frames": frames}
