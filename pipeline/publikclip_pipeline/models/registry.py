"""Model weight registry + downloader.

All weights land in PUBLIKCLIP_HOME/models/<name>. Downloads resume (Range)
and verify sha256 when one is pinned. The registry grows per milestone —
M1 adds the audio models, M3 the vision ONNX models. Entries with a
sha256 of None are verified by size-only until first release pinning.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

import httpx

from .. import config

ProgressFn = Callable[[float, str], None]


@dataclass(frozen=True)
class ModelSpec:
    name: str            # registry key + subdir name
    filename: str
    url: str
    sha256: str | None = None
    approx_mb: int = 0
    label: str = ""      # plain words for the progress line ("speaker model")
    mirrors: tuple[str, ...] = ()  # tried in order after `url` fails (any refusal or error)


REGISTRY: dict[str, ModelSpec] = {}


def register(spec: ModelSpec) -> ModelSpec:
    REGISTRY[f"{spec.name}/{spec.filename}"] = spec
    return spec


def model_path(spec: ModelSpec) -> Path:
    return config.models_dir() / spec.name / spec.filename


def is_present(spec: ModelSpec) -> bool:
    return model_path(spec).exists()


# A dropped connection or a busy server (5xx, 429) gets this many more tries, after these
# waits, before the stage stops. The .part file keeps what arrived, so a retry resumes.
RETRY_WAITS_SEC = (5.0, 20.0)


def _is_temporary(err: Exception) -> bool:
    if isinstance(err, httpx.TransportError):  # timeouts, refused or dropped connections
        return True
    status = getattr(err, "status_code", None)
    # 403 counts too: Zenodo answers a busy or shared address with 403, not 429 (blind report, Dec 22).
    return status is not None and (status >= 500 or status in (429, 403))


class DownloadError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _mb(n_bytes: int) -> str:
    return f"{n_bytes / 1e6:.0f}"


def ensure(spec: ModelSpec, progress: ProgressFn, sleep: Callable[[float], None] | None = None) -> Path:
    """Download with resume and retries; verify sha256 when pinned."""
    import time

    dest = model_path(spec)
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    sleep = sleep or time.sleep
    urls = (spec.url, *spec.mirrors)
    for i, url in enumerate(urls):
        attempt = replace(spec, url=url)
        waits = list(RETRY_WAITS_SEC) if i == len(urls) - 1 else []  # wait only on the last source
        while True:
            try:
                _download(attempt, dest, progress)
                return dest
            except Exception as err:  # noqa: BLE001 - sorted below
                if waits and _is_temporary(err):
                    wait = waits.pop(0)
                    progress(-1, f"The download of the {spec.label or spec.name} stopped ({err}). Trying again in {wait:.0f} s…")
                    sleep(wait)
                    continue
                if i < len(urls) - 1:  # any failure moves to the next source
                    progress(-1, f"The first server refused the {spec.label or spec.name} ({err}). Trying another server…")
                    dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)
                    break
                raise
    raise AssertionError("unreachable")


def _download(spec: ModelSpec, dest: Path, progress: ProgressFn) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    offset = tmp.stat().st_size if tmp.exists() else 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    what = f"the {spec.label}" if spec.label else spec.name
    with httpx.stream(
        "GET", spec.url, headers=headers, follow_redirects=True, timeout=config.HTTP_TIMEOUT
    ) as res:
        if res.status_code == 200 and offset:
            offset = 0  # server ignored Range; start over
            tmp.unlink(missing_ok=True)
        elif res.status_code == 416 and offset:
            # No byte after these: a stop hit after the last one, before the rename. Start over.
            tmp.unlink(missing_ok=True)
            return _download(spec, dest, progress)
        elif res.status_code not in (200, 206):
            raise DownloadError(
                f"Model download failed for {spec.name}: HTTP {res.status_code}", res.status_code
            )
        total = int(res.headers.get("content-length", 0)) + offset
        seen = offset
        with open(tmp, "ab") as fh:
            for chunk in res.iter_bytes():
                fh.write(chunk)
                seen += len(chunk)
                if total:
                    progress(seen / total, f"Downloading {what} ({_mb(seen)} of {_mb(total)} MB, one time)")
    if spec.sha256:
        digest = hashlib.sha256()
        with open(tmp, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != spec.sha256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"Checksum mismatch for {spec.name} — download corrupted, please retry."
            )
    tmp.replace(dest)
