"""Per-clip edit state, persisted as <job_dir>/clip_edits.json.

The app writes this file directly (Rust fs) and the pipeline reads it at
render-clip time — artifacts-are-truth, same as every checkpoint. Defaults
for a clip that has never been edited come from the score checkpoint."""

from __future__ import annotations

import json
from pathlib import Path

from ..jobs import queue
from .timeline import ClipEdit


def path_for(job_dir: Path) -> Path:
    return job_dir / "clip_edits.json"


def _raw_edits(job_dir: Path) -> dict:
    p = path_for(job_dir)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def load(job_dir: Path) -> dict[str, ClipEdit]:
    return {k: ClipEdit.from_json(v) for k, v in _raw_edits(job_dir).items()}


def save(job_dir: Path, edits: dict[str, ClipEdit]) -> None:
    _save_raw(job_dir, {k: e.to_json() for k, e in edits.items()})


def save_one(job_dir: Path, clip_idx: int, edit: ClipEdit) -> None:
    entries = _raw_edits(job_dir)
    entries[str(clip_idx)] = edit.to_json()
    _save_raw(job_dir, entries)


def _save_raw(job_dir: Path, entries: dict) -> None:
    with queue.whole_file(path_for(job_dir)) as tmp:
        tmp.write_text(json.dumps(entries, indent=1), encoding="utf-8")


def _migrate_overlays(edit: ClipEdit) -> ClipEdit:
    """Overlays still sitting on RETIRED defaults get moved to the
    face-safe band; user-customized values are untouched."""
    for o in edit.overlays:
        if abs(o.y - 0.28) < 0.02 or abs(o.y - 0.10) < 0.02:
            o.y = 0.04
        if abs(o.scale - 0.62) < 0.02 or abs(o.scale - 0.42) < 0.02:
            o.scale = 0.38
    return edit


def has_saved_edit(job_dir: Path, clip_idx: int) -> bool:
    """True when clip_edits.json has an explicit saved entry for clip_idx."""
    return str(clip_idx) in _raw_edits(job_dir)


def render_entry(job_dir: Path, clip_idx: int) -> tuple[dict, dict]:
    path = job_dir / "render.json"
    if not path.is_file():
        return {}, {}
    data = queue.read_json_compat(path)["data"]
    camera = job_dir / "camera.json"
    if "trajectories" not in data and camera.is_file():  # clips made before the render kept its camera
        made_with = queue.read_json_compat(camera)["data"]
        data.update({k: made_with[k] for k in ("trajectories", "camera_settings") if k in made_with})
    return data, next((e for e in data.get("outputs", []) if e["clip"] == clip_idx), {})


def edit_for_clip(job_dir: Path, clip_idx: int, score_clip: dict, render_data=None, entry=None) -> ClipEdit:
    """Read the user's overrides, falling back to the automatic clip when available."""
    from . import auto_replay

    raw = _raw_edits(job_dir).get(str(clip_idx))
    if render_data is None:
        render_data, entry = render_entry(job_dir, clip_idx)
    if auto_replay.is_automatic(render_data, entry):
        baseline = auto_replay.defaults(entry, auto_replay.read_source(entry))
        baseline.automatic = True
        combined = {**baseline.to_json(), **(raw or {}), "automatic": True}
        if raw and not raw.get("automatic"):
            # Old editors initialized these bounds from score.json. A handle
            # that still has that default follows the actual cut instead.
            for edge in ("start", "end"):
                if raw.get(edge) == score_clip.get(edge):
                    combined[edge] = getattr(baseline, edge)
        if combined["end"] <= combined["start"]:
            combined.update(start=baseline.start, end=baseline.end)
        return _migrate_overlays(ClipEdit.from_json(combined))
    if raw is not None:
        return _migrate_overlays(ClipEdit.from_json(raw))
    return ClipEdit(start=float(score_clip["start"]), end=float(score_clip["end"]))
