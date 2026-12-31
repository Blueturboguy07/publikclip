"""Content-addressed clip pictures shared by the PC publisher and desktop reader."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from . import boundrun

BRANCH = "pc-thumbs"
REF = f"refs/heads/{BRANCH}"
SIZE = (270, 480)
MAX_JPEG_BYTES = 40_000
MAX_BRANCH_BYTES = 12_000_000
CLIP_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
NAME = re.compile(r"([A-Za-z0-9_-]{1,80})\.([0-9a-f]{16})\.jpg")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def matches(name: Any, clip_id: Any) -> bool:
    match = NAME.fullmatch(name) if isinstance(name, str) else None
    return match is not None and match[1] == clip_id


def rows(status: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for key in ("posts", "stored_clips"):
        entries = status.get(key)
        if isinstance(entries, list):
            yield from (entry for entry in entries if isinstance(entry, dict))


def valid_jpeg(data: bytes) -> bool:
    try:
        from PIL import Image
    except ImportError:
        return False

    if not 0 < len(data) <= MAX_JPEG_BYTES or not data.endswith(b"\xff\xd9"):
        return False
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            if image.size != SIZE:
                return False
            image.load()
            return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def atomic_write(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def git(args: list[str], cwd: Path, *, timeout: float = 15, stdin: bytes | None = None,
        settings: dict[str, str] | None = None) -> bytes:
    argv = ["git", *args]
    proc = subprocess.Popen(
        argv, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", **(settings or {})},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        out, _ = proc.communicate(stdin, timeout=timeout)
    except BaseException:
        boundrun.kill_tree(proc)  # git starts helpers of its own, which outlived a plain kill (HG1)
        raise
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, out)
    return out


def cache_file(cache: Path, name: str) -> Path | None:
    path = cache / name
    if not path.is_file() or path.is_symlink() or cache.is_symlink():
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_JPEG_BYTES + 1)
        if name.endswith(f".{digest(data)}.jpg") and valid_jpeg(data):
            return path.absolute()
    except OSError:
        pass
    return None


def fetch(cache: Path, remote: str, names: set[str], *, timeout: float = 8,
          git_config: tuple[str, ...] = ()) -> None:
    """Copy requested JPEG blobs from the current branch, without checking it out."""
    if not names or timeout <= 0:
        return
    deadline = time.monotonic() + timeout

    def run(args: list[str], *, stdin: bytes | None = None) -> bytes:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return git([*git_config, *args], repo, timeout=left, stdin=stdin)

    try:
        cache.mkdir(parents=True, exist_ok=True)
        if cache.is_symlink():
            return
        wanted = {name.encode("ascii") for name in names if NAME.fullmatch(name) and not cache_file(cache, name)}
        if not wanted:
            return
        with tempfile.TemporaryDirectory(prefix="autoclip-thumbs-read-") as folder:
            repo = Path(folder)
            run(["init", "--quiet", "--bare"])
            run(["-c", "fetch.fsckObjects=true", "fetch", "--quiet", "--depth=1", "--no-tags", "--", remote, REF])
            entries = run(["ls-tree", "-lz", "FETCH_HEAD"]).split(b"\0")
            blobs = []
            total = 0
            for entry in entries:
                meta, _, name = entry.partition(b"\t")
                if name not in wanted:
                    continue
                mode, kind, oid, size = meta.split()
                if mode != b"100644" or kind != b"blob" or not size.isdigit():
                    continue
                size_bytes = int(size)
                if not 0 < size_bytes <= MAX_JPEG_BYTES or total + size_bytes > MAX_BRANCH_BYTES:
                    continue
                blobs.append((name.decode("ascii"), oid, size_bytes))
                total += size_bytes
            if not blobs:
                return
            payload = io.BytesIO(run(["cat-file", "--batch"], stdin=b"".join(oid + b"\n" for _, oid, _ in blobs)))
            for name, oid, size in blobs:
                if time.monotonic() >= deadline:
                    return
                if payload.readline() != oid + f" blob {size}\n".encode("ascii"):
                    return
                data = payload.read(size)
                if payload.read(1) != b"\n":
                    return
                if name.endswith(f".{digest(data)}.jpg") and valid_jpeg(data):
                    atomic_write(cache / name, data)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # A picture failure is independent of a status read.


def app_cache() -> Path:
    return Path(os.environ.get("PUBLIKCLIP_HOME") or Path.home() / ".publikclip") / "pc-thumbs"


def attach_local(status: dict[str, Any], cache: Path, *, remote: str | None = None, timeout: float = 8,
                 git_config: tuple[str, ...] = ()) -> None:
    """Only this machine can supply a local file path."""
    found: dict[str, Path | None] = {}
    for row in rows(status):
        row.pop("thumb_path", None)
        name = row.get("thumb_file")
        if matches(name, row.get("clip_id")) and name not in found:
            found[name] = cache_file(cache, name)
    missing = {name for name, path in found.items() if path is None}
    if remote and missing:
        fetch(cache, remote, missing, timeout=timeout, git_config=git_config)
        found.update({name: cache_file(cache, name) for name in missing})
    for row in rows(status):
        name = row.get("thumb_file")
        if matches(name, row.get("clip_id")) and (path := found.get(name)):
            row["thumb_path"] = str(path)


def attach_published(status: dict[str, Any], home: Path, byte_budget: int) -> None:
    """Advertise only pictures confirmed by the previous successful branch publication."""
    try:
        path = home / "thumbs" / "published.json"
        with path.open("rb") as stream:
            names = json.loads(stream.read(1_000_000))
        if not isinstance(names, dict):
            return
    except (OSError, ValueError):
        return
    for row in rows(status):
        clip_id = row.get("clip_id")
        name = names.get(clip_id) if isinstance(clip_id, str) else None
        if matches(name, clip_id):
            cost = len(name) + len(',"thumb_file":""')
            if cost <= byte_budget:
                row["thumb_file"] = name
                byte_budget -= cost
