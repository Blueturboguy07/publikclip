"""Measure border and blur-band evidence in decoded frames of a finished clip."""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
from pathlib import Path

_WIDTH, _HEIGHT = 180, 320
_HZ = 8
_DIRECTIONS = ("top", "bottom", "left", "right")


def _step(before: bytes, after: bytes) -> bool:
    changes = [abs(a - b) for a, b in zip(before, after)]
    return sum(changes) >= 8 * len(changes) and sum(x >= 11 for x in changes) >= 0.30 * len(changes)


def _step_full(before: bytes, after: bytes) -> bool:
    changes = sorted(abs(a - b) for a, b in zip(before[::2], after[::2]))
    return changes[len(changes) // 2] >= 9 and sum(x >= 9 for x in changes) >= 0.50 * len(changes)


def _straight(lines: list[bytes], k: int) -> bool:
    """Is the step at line `k` one straight seam? A horizon or a shoulder steps at a different depth in each part.
    The outer parts decide, as a headline may cover the center of a real seam."""
    size = len(lines[0]) // 12
    at = []
    for part in (0, 1, 10, 11):
        span = range(part * size, (part + 1) * size)
        first = next((i for i in range(max(0, k - 20), min(len(lines) - 2, k + 16))
                      if sum(abs(lines[i][x] - lines[i + 2][x]) for x in span) >= 8 * size), None)
        if first is not None:
            at.append(first)
    at.sort()
    return any(at[n + 2] - at[n] <= 2 for n in range(len(at) - 2))


def _edge(lines: list[bytes], *, horizontal: bool) -> tuple[str, int] | None:
    """Look for a matte or a step from a smooth edge band into detailed picture."""
    width = len(lines[0])
    lo = width // 16
    rows = [row[lo:width - lo:3] for row in lines]
    limit = len(rows) * 2 // 5
    origin = statistics.median(rows[0])
    solid = 0
    for row in rows[:limit]:
        if sum(abs(p - origin) <= 5 for p in row) < len(row) * 0.97:
            break
        solid += 1
    if 2 <= solid < limit:
        after = rows[solid:solid + 3]
        if any(sum(abs(p - origin) > 19 for p in row) > len(row) * 0.70 for row in after):
            return "border", solid

    edge_min = max(6, len(rows) // 25)
    # Check the two margins separately. A centered caption, a face, or a
    # change in texture in just one part of the picture cannot form a seam.
    # Margins also let us see the seam when a headline covers its center.
    span = width // (6 if horizontal else 4)
    left = [row[:span:2] for row in lines[:limit + 10]]
    right = [row[-span::2] for row in lines[:limit + 10]]
    spread = [
        sum(abs(a - b) for row in (lhs, rhs) for a, b in zip(row, row[1:])) / (len(lhs) + len(rhs) - 2)
        for lhs, rhs in zip(left, right)
    ]
    for k in range(edge_min, limit):
        outer = statistics.mean(spread[max(0, k - 12):k - 2])
        band_outer = statistics.mean(spread[:k - 2])
        inner = statistics.mean(spread[k + 2:k + 10])
        if outer > 4.0 or band_outer > 4.5 or inner < max(6.0, 2.6 * outer):
            continue
        if any(_step(left[i], left[j]) and _step(right[i], right[j]) and _step_full(lines[i], lines[j])
               for i, j in ((k - 2, k), (k - 1, k + 1), (k, k + 2))) and _straight(lines, k):
            return "blur band", k
    return None


def _frame_edges(frame: bytes) -> dict[str, tuple[str, int]]:
    rows = [frame[i:i + _WIDTH] for i in range(0, len(frame), _WIDTH)]
    cols = [frame[i::_WIDTH] for i in range(_WIDTH)]
    found = {}
    for name, lines in zip(_DIRECTIONS, (rows, rows[::-1], cols, cols[::-1])):
        hit = _edge(lines, horizontal=name in ("top", "bottom"))
        if hit is not None:
            found[name] = hit
    return found


def measure(path: str | Path) -> dict:
    """Inspect pixels and stream geometry. A failed inspection never certifies a clip."""
    result = {"passed": False, "frames_checked": 0}
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return {**result, "reason": "Full-screen picture could not be checked because ffmpeg or ffprobe is unavailable."}
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=10,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        w, h = stream["width"], stream["height"]
        sar = stream.get("sample_aspect_ratio")
        rotation = next(
            (int(float(s["rotation"])) for s in stream.get("side_data_list", []) if "rotation" in s),
            int(float((stream.get("tags") or {}).get("rotate") or 0)),
        )
        if (w, h) != (1080, 1920) or sar not in (None, "N/A", "1:1") or rotation % 360:
            return {**result, "width": w, "height": h, "reason": "Full-screen clip must be 1080 by 1920 with square pixels."}
        read = subprocess.run(
            [ffmpeg, "-v", "error", "-xerror", "-nostdin", "-threads", "2", "-filter_threads", "1", "-i", str(path),
             "-map", "0:v:0", "-vf", f"fps={_HZ}:round=up,scale={_WIDTH}:{_HEIGHT}:flags=area,format=gray",
             "-an", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=90,
        )
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, TypeError, ValueError):
        return {**result, "reason": "Full-screen picture could not be checked because the finished video could not be read."}
    size = _WIDTH * _HEIGHT
    if not read.stdout or len(read.stdout) % size:
        return {**result, "reason": "Full-screen picture could not be checked because no complete frame was decoded."}
    previous: dict[str, tuple[str, int]] = {}
    violations: dict[tuple[str, str], dict] = {}
    for n, offset in enumerate(range(0, len(read.stdout), size)):
        hits = _frame_edges(read.stdout[offset:offset + size])
        for edge, (kind, depth) in hits.items():
            old = previous.get(edge)
            if (kind == "border" and depth >= 4) or (old and old[0] == kind and abs(old[1] - depth) <= 2):
                at = round((n - 1 if old and old[0] == kind and abs(old[1] - depth) <= 2 else n) / _HZ, 3)
                violations.setdefault((edge, kind), {"edge": edge, "kind": kind, "time_s": at})
        previous = hits
    count = len(read.stdout) // size
    if not violations:
        return {"passed": True, "frames_checked": count}
    first = next(iter(violations.values()))
    return {**result, "frames_checked": count, **first, "violations": list(violations.values()),
            "reason": f"Full-screen rule failed: {first['kind']} at the {first['edge']} edge around {first['time_s']:g} seconds."}
