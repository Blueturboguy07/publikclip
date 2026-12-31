"""SQLite-backed job store with per-stage checkpoints.

Design (PLAN.md §3): artifacts on disk are the truth; the DB is bookkeeping.
A stage is complete iff its DB row says done AND its checkpoint JSON exists
with the current schema_version. Kill the process at any point and `resume`
re-runs only the stages whose checkpoints are missing or stale.

Checkpoint files live at <job_dir>/<stage>.json as an envelope:

    {"stage": ..., "schema_version": ..., "created_at": ..., "data": {...}}

Writes are atomic (tmp + rename) so a crash mid-write never leaves a
half-checkpoint that resume would trust.
"""

from __future__ import annotations

import contextlib
import json
import locale
import sqlite3
import time
import traceback
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from dataclasses import dataclass
from glob import escape
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .. import compat, config

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    source_type TEXT NOT NULL,          -- 'url' | 'file'
    source TEXT NOT NULL,
    title TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending|running|done|failed
    error TEXT,
    settings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_runs (
    job_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,               -- running|done|failed
    schema_version INTEGER NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    error TEXT,
    PRIMARY KEY (job_id, stage)
);
"""


@dataclass
class Job:
    id: str
    created_at: float
    source_type: str
    source: str
    title: str | None
    status: str
    error: str | None
    settings_json: str

    @property
    def dir(self) -> Path:
        return config.jobs_dir() / self.id


@contextlib.contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    config.ensure_home()
    conn = sqlite3.connect(config.db_path(), timeout=30.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


def _row_to_job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        created_at=row["created_at"],
        source_type=row["source_type"],
        source=row["source"],
        title=row["title"],
        status=row["status"],
        error=row["error"],
        settings_json=row["settings_json"],
    )


def create_job(source_type: str, source: str, settings_json: str) -> Job:
    if source_type not in ("url", "file"):
        raise ValueError(f"bad source_type {source_type!r}")
    job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    with _connect() as conn:
        conn.execute(
            "INSERT INTO jobs (id, created_at, source_type, source, status, settings_json)"
            " VALUES (?, ?, ?, ?, 'pending', ?)",
            (job_id, time.time(), source_type, source, settings_json),
        )
    job = get_job(job_id)
    assert job is not None
    job.dir.mkdir(parents=True, exist_ok=True)
    # Snapshot settings into the job dir so resume never picks up new defaults.
    _atomic_write_json(job.dir / "settings.json", json.loads(settings_json))
    write_job_meta(job, status="pending")
    return job


def get_job(job_id: str) -> Job | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row else None


def list_jobs(limit: int = 50) -> list[Job]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row_to_job(r) for r in rows]


def set_job_status(job_id: str, status: str, error: str | None = None, title: str | None = None) -> None:
    with _connect() as conn:
        if title is not None:
            conn.execute(
                "UPDATE jobs SET status = ?, error = ?, title = ? WHERE id = ?",
                (status, error, title, job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status = ?, error = ? WHERE id = ?", (status, error, job_id)
            )
    job = get_job(job_id)
    if job is not None:
        write_job_meta(job, status=status, error=error)


def write_job_meta(job: "Job", status: str, error: str | None = None) -> None:
    """job.json beside the checkpoints: the source as given and the last status, for the
    app's SESSIONS list (it reads files, not the database). Never fails the job."""
    try:
        _atomic_write_json(
            job.dir / "job.json",
            {
                "source_type": job.source_type,
                "source": job.source,
                "status": status,
                "error": error,
                "updated_at": time.time(),
            },
        )
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Checkpoints


def _atomic_write_json(path: Path, payload: Any) -> None:
    # encoding= is not optional: Python's default on Windows is the ANSI code
    # page, so a checkpoint with an em-dash in a summary was not valid UTF-8
    # and the app's reader (Rust, strict UTF-8) dropped the whole stage —
    # the Oct 2 2026 "12 clips, no video, scored by —" report.
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


REPLACE_WAIT_S = 8.0


def _swap_open_output(new: Path, dest: Path) -> bool:
    """Publish when Windows allows renaming an open target, and roll back if publishing fails."""
    aside = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex}.old{dest.suffix}")
    try:
        dest.replace(aside)
    except OSError:
        return False
    try:
        new.replace(dest)
    except BaseException as err:
        aside.replace(dest)
        if not isinstance(err, PermissionError):
            raise
        return False
    return True


def replace_with_retry(new: Path, dest: Path, *, wait_s: float = REPLACE_WAIT_S) -> None:
    """Retry Windows file sharing failures while keeping the old file in place."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            new.replace(dest)
            break
        except PermissionError as err:
            # Access denied can mean the open target allows a rename but cannot be overwritten.
            win_error = getattr(err, "winerror", None)
            if err.errno is not None and win_error not in (5, 32, 33):
                raise
            if win_error == 5 and _swap_open_output(new, dest):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.25, remaining))
    for old in dest.parent.glob(f".{escape(dest.stem)}.*.old{escape(dest.suffix)}"):
        try:
            old.unlink()
        except OSError:
            pass  # The reader still has it open. A later replacement will clean it up.


@contextlib.contextmanager
def whole_file(dest: Path) -> Iterator[Path]:
    """A place to write `dest` that becomes `dest` only when the block ends well. Cancel can
    stop the process at any moment, and later runs trust a file that exists: half a video or
    half a sound file must never carry the final name."""
    tmp = dest.with_name(f"{dest.stem}.part{dest.suffix}")
    yield tmp
    try:
        replace_with_retry(tmp, dest)
    except PermissionError as err:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Close {dest.name} in any other app and try again.") from err
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def read_text_compat(path: Path) -> str:
    """UTF-8, with a way back for files written before 0.2.6 on Windows in
    the ANSI code page: those decode with the local code page, replacing
    what cannot be mapped, so an old job still resumes and still opens."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(locale.getpreferredencoding(False) or "cp1252", errors="replace")


def read_json_compat(path: Path) -> Any:
    return json.loads(read_text_compat(path))


def checkpoint_path(job: Job, stage: str) -> Path:
    return job.dir / f"{stage}.json"


def write_checkpoint(job: Job, stage: str, schema_version: int, data: dict) -> None:
    envelope = {
        "stage": stage,
        "schema_version": schema_version,
        "created_at": time.time(),
        "data": data,
    }
    _atomic_write_json(checkpoint_path(job, stage), envelope)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO stage_runs (job_id, stage, status, schema_version, started_at, finished_at)"
            " VALUES (?, ?, 'done', ?, ?, ?)"
            " ON CONFLICT(job_id, stage) DO UPDATE SET"
            "   status='done', schema_version=excluded.schema_version,"
            "   finished_at=excluded.finished_at, error=NULL",
            (job.id, stage, schema_version, time.time(), time.time()),
        )


def read_checkpoint(job: Job, stage: str, schema_version: int) -> dict | None:
    """Return the stage's data dict iff a checkpoint with the expected
    schema_version exists and parses. Anything else means 're-run me'."""
    path = checkpoint_path(job, stage)
    if not path.exists():
        return None
    try:
        envelope = read_json_compat(path)
    except (json.JSONDecodeError, OSError):
        return None
    if envelope.get("schema_version") != schema_version:
        return None
    data = envelope.get("data")
    return data if isinstance(data, dict) else None


def note_camera_of_clips(job_dir: Path) -> None:
    """Before 0.2.15 the render checkpoint did not say which camera its clips have: only camera.json
    knew. Write it down before a camera change replaces that file, because the change can be stopped.
    A camera made after the clips is from a change that was stopped then: nobody knows theirs."""
    clips_path = job_dir / "render.json"
    try:
        clips, camera = read_json_compat(clips_path), read_json_compat(job_dir / "camera.json")
    except (json.JSONDecodeError, OSError):
        return
    if "trajectories" in clips["data"] or camera["created_at"] > clips["created_at"]:
        return
    known = {key: camera["data"][key] for key in ("trajectories", "camera_settings") if key in camera["data"]}
    clips["data"].update(known)
    _atomic_write_json(clips_path, clips)


def mark_stage(job_id: str, stage: str, status: str, schema_version: int, error: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO stage_runs (job_id, stage, status, schema_version, started_at, error)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(job_id, stage) DO UPDATE SET"
            "   status=excluded.status, schema_version=excluded.schema_version,"
            "   error=excluded.error,"
            "   started_at=CASE WHEN excluded.status='running' THEN excluded.started_at ELSE stage_runs.started_at END,"
            "   finished_at=CASE WHEN excluded.status='running' THEN NULL ELSE ? END",
            (job_id, stage, status, schema_version, time.time(), error, time.time()),
        )


def stage_statuses(job_id: str) -> dict[str, str]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT stage, status FROM stage_runs WHERE job_id = ?", (job_id,)
        ).fetchall()
    return {r["stage"]: r["status"] for r in rows}


# ---------------------------------------------------------------------------
# Stage runner


class StageError(Exception):
    """A stage failed in a way the user can act on. Message is user-facing."""


def describe_error(err: BaseException) -> str:
    """``Type: message`` for an unexpected crash. ``repr(err)`` drops the one
    thing an OSError is about — its filename: the packaged app reported
    ``FileNotFoundError(2, 'No such file or directory')`` and never said the
    missing file was ``ffmpeg``. ``str(err)`` keeps it."""
    text = str(err) or repr(err)
    return f"{type(err).__name__}: {text}"


def _write_error_traceback(job: "Job", stage_name: str) -> None:
    """Append the active exception's full traceback to <job_dir>/error.txt.
    Must be called from inside an ``except`` block. Never raises: the caller is
    already handling a failure and the reported error must stay unchanged."""
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job_dir = job.dir
        job_dir.mkdir(parents=True, exist_ok=True)
        with open(job_dir / "error.txt", "a", encoding="utf-8") as fh:
            fh.write(f"=== {stamp} stage={stage_name} ===\n{traceback.format_exc()}\n")
    except Exception:  # noqa: BLE001
        pass


ProgressFn = Callable[[str, float, str], None]  # (stage, fraction 0..1 or -1, message)


@dataclass
class StageContext:
    job: Job
    settings: "config.Settings"
    progress: ProgressFn

    @property
    def job_dir(self) -> Path:
        return self.job.dir

    def emit(self, fraction: float, message: str, stage: str = "", **extra) -> None:
        # `extra` (e.g. mode="music") rides on the JSONL progress event; callers
        # that pass none keep the plain three-argument progress call.
        self.progress(stage, fraction, message, **extra)


class Stage:
    """Subclass contract: set `name` + `schema_version`, implement run().

    run() returns a JSON-serializable dict; the runner checkpoints it. A stage
    that also produces file artifacts must verify them in artifacts_ok() so a
    deleted media file invalidates the checkpoint even when the JSON survives.
    """

    name: str = ""
    schema_version: int = 1

    def run(self, ctx: StageContext) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def artifacts_ok(self, ctx: StageContext, data: dict) -> bool:
        return True


def _emit_progress(progress: ProgressFn, stage: str, fraction: float, message: str, **extra: Any) -> None:
    if extra:
        try:
            progress(stage, fraction, message, **extra)
            return
        except TypeError:
            pass
    progress(stage, fraction, message)


def _research_progress_extra(stage_name: str, payload: Any) -> dict[str, Any]:
    if stage_name != "research" or not isinstance(payload, dict):
        return {}
    brief = payload.get("brief")
    refs = brief.get("references") if isinstance(brief, dict) else None
    extra: dict[str, Any] = {
        "status": str(payload.get("status") or "done"),
        "has_brief": bool(isinstance(brief, dict)),
        "ref_count": len(refs) if isinstance(refs, list) else 0,
    }
    if payload.get("reason"):
        extra["reason"] = payload["reason"]
    if payload.get("top_up_url"):
        extra["top_up_url"] = payload["top_up_url"]
    return extra


def run_stages(job: Job, stages: Iterable[Stage], progress: ProgressFn) -> dict[str, dict]:
    """Run stages in order, skipping fresh checkpoints. Returns stage->data."""
    settings = config.Settings.from_json(json.loads(job.settings_json))
    ctx = StageContext(job=job, settings=settings, progress=progress)
    results: dict[str, dict] = {}
    set_job_status(job.id, "running")
    compat.limit_waits()
    for stage in stages:
        cached = read_checkpoint(job, stage.name, stage.schema_version)
        if cached is not None and stage.artifacts_ok(ctx, cached):
            results[stage.name] = cached
            _emit_progress(progress, stage.name, 1.0, "cached", **_research_progress_extra(stage.name, cached))
            continue
        mark_stage(job.id, stage.name, "running", stage.schema_version)
        if not (stage.name == "research" and str(settings.llm_mode or "publik").strip().lower() != "publik"):
            progress(stage.name, -1.0, "starting")
        # An earlier stage may have imported speechbrain (TRANSCRIBE does,
        # through whisperx). Guard its lazy modules before this stage's code
        # walks sys.modules (compat.py: the Windows SPEAKERS ImportError).
        compat.harden_speechbrain_lazy_modules()
        try:
            data = stage.run(_ctx_for(ctx, stage.name, results))
        except StageError as err:
            _write_error_traceback(job, stage.name)
            mark_stage(job.id, stage.name, "failed", stage.schema_version, str(err))
            set_job_status(job.id, "failed", f"{stage.name}: {err}")
            raise
        except Exception as err:  # noqa: BLE001 - record then re-raise
            _write_error_traceback(job, stage.name)
            mark_stage(job.id, stage.name, "failed", stage.schema_version, describe_error(err))
            set_job_status(job.id, "failed", f"{stage.name}: {describe_error(err)}")
            raise
        write_checkpoint(job, stage.name, stage.schema_version, data)
        results[stage.name] = data
        if stage.name == "research" and isinstance(data, dict):
            r_extra = _research_progress_extra(stage.name, data)
            _emit_progress(progress, stage.name, 1.0, r_extra.get("status", "done"), **r_extra)
        else:
            progress(stage.name, 1.0, "done")
    set_job_status(job.id, "done", None)
    return results


@dataclass
class _StageScopedContext(StageContext):
    stage_name: str = ""
    prior: dict[str, dict] | None = None

    def emit(self, fraction: float, message: str, stage: str = "", **extra) -> None:
        self.progress(stage or self.stage_name, fraction, message, **extra)


def _ctx_for(ctx: StageContext, stage_name: str, prior: dict[str, dict]) -> _StageScopedContext:
    return _StageScopedContext(
        job=ctx.job,
        settings=ctx.settings,
        progress=ctx.progress,
        stage_name=stage_name,
        prior=prior,
    )
