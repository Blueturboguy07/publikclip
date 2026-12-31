"""Optional PC worker. The remote tick never waits for picture generation or Git."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from . import selfupdate, thumbnails as thumb
from .post.cover import cover_path_for

MAX_NEW = 12
FRAME_TIMEOUT = 3.0
GENERATION_BUDGET = 40.0
TARGET_BYTES = 20_000


def launch(home: Path, database: Path, repo: Path, status_file: Path) -> None:
    priority = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    flags = (selfupdate.HANDOFF_FLAGS, selfupdate.HANDOFF_FLAGS & ~selfupdate.CREATE_BREAKAWAY_FROM_JOB)
    for creationflags in flags if os.name == "nt" else (0,):
        try:
            subprocess.Popen(
                [sys.executable, "-m", __name__, str(home), str(database), str(repo), str(status_file)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=creationflags | priority, start_new_session=os.name != "nt",
            )
            return
        except OSError:
            continue


def make_jpeg(video: Path, ffmpeg: str, deadline: float) -> bytes | None:
    from PIL import Image, ImageOps, ImageStat

    best = None
    best_score = 0.0
    width, height = thumb.SIZE
    filters = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
               f"crop={width}:{height},setsar=1")
    cover = cover_path_for(video)
    sources = [(video, second) for second in (1, 3, 0)] if video.is_file() else []
    if cover.is_file():
        sources.append((cover, 0))
    for path, second in sources:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
                 # ffmpeg returns no frame from a still picture when it is asked to seek, even to 0.
                 *(["-ss", str(second)] if second else []), "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-vf", filters,
                 "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(FRAME_TIMEOUT, left),
                creationflags=(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode or len(result.stdout) != width * height * 3:
            continue
        image = Image.frombytes("RGB", thumb.SIZE, result.stdout)
        light = ImageStat.Stat(ImageOps.grayscale(image))
        contrast = light.stddev[0]
        if 18 < light.mean[0] < 245 and contrast >= 10 and contrast > best_score:
            best, best_score = image, contrast
    if best is None:
        return None
    for quality in (80, 65, 50, 35, 20, 10):
        output = io.BytesIO()
        best.save(output, "JPEG", quality=quality, optimize=True)
        data = output.getvalue()
        if len(data) <= TARGET_BYTES or (quality == 10 and len(data) <= thumb.MAX_JPEG_BYTES):
            return data
    return None


def _publish(repo: Path, pictures: dict[str, bytes]) -> bool:
    origin = thumb.git(["remote", "get-url", "origin"], repo).decode().strip()
    if not origin:
        return False
    local_origin = repo / origin
    if local_origin.exists():
        origin = str(local_origin.resolve())
    previous = thumb.git(["ls-remote", "--refs", "--", origin, thumb.REF], repo).split()
    if not previous and not pictures:
        return True
    with tempfile.TemporaryDirectory(prefix="autoclip-thumbs-write-") as directory:
        tmp = Path(directory)
        thumb.git(["init", "--quiet"], tmp)
        for name, data in pictures.items():
            (tmp / name).write_bytes(data)
        thumb.git(["add", "--force", "--", "."], tmp)
        tree = thumb.git(["write-tree"], tmp).decode().strip()
        # A fixed parentless commit is identical for the same filenames and bytes.
        date = "2000-01-01T00:00:00Z"
        identity = {
            "GIT_AUTHOR_NAME": "autoclip-remote", "GIT_COMMITTER_NAME": "autoclip-remote",
            "GIT_AUTHOR_EMAIL": "autoclip-remote@localhost", "GIT_COMMITTER_EMAIL": "autoclip-remote@localhost",
            "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
        }
        head = thumb.git(["-c", "commit.gpgsign=false", "commit-tree", tree, "-m", "pc thumbs"],
                         tmp, settings=identity).decode().strip()
        old_head = previous[0].decode("ascii") if previous else ""
        if old_head == head:
            return True
        thumb.git(["push", "--quiet", f"--force-with-lease={thumb.REF}:{old_head}", "--",
                   origin, f"{head}:{thumb.REF}"], tmp, timeout=45)
    return True


def publish(home: Path, database: Path, repo: Path, status: dict[str, Any]) -> bool:
    """Generate missing pictures, then publish the newest currently listed pictures within the byte cap.

    True means the publication is up to date, also when some or all pictures could not be made (TH2).
    """
    from .loop import LoopLock

    folder = home / "thumbs"
    lock = LoopLock(folder / "worker.lock")
    try:
        if not lock.acquire():
            return False
        wanted: dict[str, str] = {}
        for row in thumb.rows(status):
            clip_id = row.get("clip_id")
            if isinstance(clip_id, str) and thumb.CLIP_ID.fullmatch(clip_id):
                date = str(row.get("posted_at") or row.get("made_at") or "")
                wanted[clip_id] = max(wanted.get(clip_id, ""), date)

        media: dict[str, Path] = {}
        if wanted:
            with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)) as conn:
                media = {cid: Path(path).absolute() for cid, path in conn.execute("SELECT id, path FROM clips")
                         if cid in wanted and path}

        order = sorted(wanted, key=lambda cid: (wanted[cid], cid), reverse=True)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            _generate(folder, order, media, ffmpeg)

        names: dict[str, str] = {}
        pictures: dict[str, bytes] = {}
        total = 0
        for cid in order:
            path = folder / f"{cid}.jpg"
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as stream:
                    data = stream.read(thumb.MAX_JPEG_BYTES + 1)
            except OSError:
                continue
            if not thumb.valid_jpeg(data):
                continue
            if total + len(data) > thumb.MAX_BRANCH_BYTES:
                break
            name = f"{cid}.{thumb.digest(data)}.jpg"
            names[cid], pictures[name] = name, data
            total += len(data)

        if not _publish(repo, pictures):
            return False
        thumb.atomic_write(folder / "published.json", json.dumps(names, separators=(",", ":")).encode())
        return True
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        return False
    finally:
        lock.release()


def _generate(folder: Path, order: list[str], media: dict[str, Path], ffmpeg: str) -> None:
    candidates = [cid for cid in order if cid in media and not (folder / f"{cid}.jpg").is_file()
                  and (media[cid].is_file() or cover_path_for(media[cid]).is_file())]
    cursor = folder / "cursor"
    try:
        previous = cursor.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        previous = ""
    if previous in candidates:
        start = candidates.index(previous) + 1
        candidates = candidates[start:] + candidates[:start]
    deadline = time.monotonic() + GENERATION_BUDGET
    for cid in candidates[:MAX_NEW]:
        if time.monotonic() >= deadline:
            break
        data = make_jpeg(media[cid], ffmpeg, deadline)
        if data is not None:
            thumb.atomic_write(folder / f"{cid}.jpg", data)
        thumb.atomic_write(cursor, cid.encode("ascii"))


def main() -> int:
    if hasattr(os, "nice"):
        os.nice(5)
    home, database, repo, status_file = map(Path, sys.argv[1:])
    try:
        status = json.loads(status_file.read_bytes())
        return int(not publish(home, database, repo, status))
    except (OSError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
