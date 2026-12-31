"""Publish render proof alongside the exact video it describes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..jobs.queue import whole_file


def file_sha256(path: Path) -> str:
    with path.open("rb") as media:
        return hashlib.file_digest(media, "sha256").hexdigest()


def write_render_evidence(path: Path, evidence: dict, *, sha256: str) -> dict:
    proof = {**evidence, "clip_sha256": sha256}
    with whole_file(path.with_suffix(".evidence.json")) as tmp:
        tmp.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
    return proof
