"""Shared helpers for blind AB13-AB20 tests (editable jobs, janitor caps, use_edit, ownership)."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
GB = 10**9

_MP4_CACHE_DIR = Path(tempfile.mkdtemp(prefix="ab13_mp4_cache_"))
atexit.register(shutil.rmtree, _MP4_CACHE_DIR, True)
_MP4_CACHE: dict[tuple[int, int, int, str, bool], Path] = {}

_DiskUsage = namedtuple("usage", "total used free")


class FakeDisk:
    """Deterministic shutil.disk_usage stand-in for AB13/AB14/AB20 tests."""

    def __init__(self, free_gb: float = 500.0, total_gb: float = 2000.0) -> None:
        self.free_gb = float(free_gb)
        self.total_gb = float(total_gb)
        self.calls: list[str] = []

    def set(self, free_gb: float) -> None:
        self.free_gb = float(free_gb)

    def __call__(self, path: Any) -> _DiskUsage:
        self.calls.append(str(path))
        free = max(0, int(round(self.free_gb * GB)))
        total = max(free, int(round(self.total_gb * GB)))
        return _DiskUsage(total, total - free, free)


def make_real_mp4(
    dest: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    duration_s: int = 18,
    pattern: str = "testsrc2",
    audio: bool = True,
) -> Path:
    """Generate (cached) a tiny real H.264/AAC MP4 and copy it to dest."""
    key = (width, height, duration_s, pattern, audio)
    cached = _MP4_CACHE.get(key)
    if cached is None or not cached.exists():
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg, "ffmpeg is required on PATH for AB16-AB19 real-video tests"
        out = _MP4_CACHE_DIR / f"v_{width}x{height}_{duration_s}s_{pattern}_{int(audio)}.mp4"
        if pattern == "bars_a":
            vsrc = f"testsrc2=size={width}x{height}:rate=2:duration={duration_s}"
        elif pattern == "bars_b":
            vsrc = f"smptebars=size={width}x{height}:rate=2:duration={duration_s}"
        elif pattern == "bars_c":
            vsrc = f"rgbtestsrc=size={width}x{height}:rate=2:duration={duration_s}"
        elif pattern == "bars_d":
            vsrc = f"color=c=navy:size={width}x{height}:rate=2:duration={duration_s},drawbox=x=100:y=200:w=400:h=600:color=yellow@1:t=fill"
        else:
            vsrc = f"{pattern}=size={width}x{height}:rate=2:duration={duration_s}"
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", vsrc]
        if audio:
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}"]
        cmd += [
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "4", "-movflags", "+faststart",
        ]
        if audio:
            cmd += ["-c:a", "aac", "-b:a", "32k", "-shortest"]
        else:
            cmd += ["-an"]
        cmd.append(str(out))
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert cp.returncode == 0, f"ffmpeg failed generating fixture: {cp.stderr}"
        _MP4_CACHE[key] = out
        cached = out
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached, dest)
    return dest


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def set_age(path: Path, hours: float, now: datetime = NOW) -> None:
    set_mtime(path, now - timedelta(hours=hours))


def age_tree(root: Path, hours: float, now: datetime = NOW) -> None:
    """Set mtime of every file and directory under root to `now - hours`."""
    files = [p for p in root.rglob("*") if p.is_file()]
    dirs = sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
    for p in files:
        set_age(p, hours, now)
    for p in [*dirs, root]:
        set_age(p, hours, now)


def seed_home(
    home: Path,
    *,
    publikclip_home: Path | None = None,
    include_pk_setting: bool = True,
    keep_editable: bool | None = None,
    editable_max_gb: float | None = None,
    min_free_gb: float | None = None,
    job_retention_h: float | None = None,
    account_id: str = "ig_ed",
    handle: str = "creator_ed",
    platform: str = "instagram",
    posting: bool = True,
) -> Any:
    """Create a real accounts.yaml and return config.load(home)."""
    from autoclip import config

    home.mkdir(parents=True, exist_ok=True)
    settings: dict[str, Any] = {"llm_engine": "claude"}
    if include_pk_setting and publikclip_home is not None:
        settings["publikclip_home"] = str(publikclip_home)
    clips_cfg: dict[str, Any] = {}
    if keep_editable is not None:
        clips_cfg["keep_editable"] = bool(keep_editable)
    if editable_max_gb is not None:
        clips_cfg["editable_max_gb"] = float(editable_max_gb)
    if clips_cfg:
        settings["clips"] = clips_cfg
    if min_free_gb is not None:
        settings["min_free_gb"] = float(min_free_gb)
    if job_retention_h is not None:
        settings["job_retention_h"] = float(job_retention_h)

    doc = {
        "settings": settings,
        "accounts": [
            {
                "id": account_id,
                "platform": platform,
                "handle": handle,
                "niche": "podcasts",
                "profile_dir": f"profiles/{account_id}",
                "active": True,
                "posting": posting,
                "active_hours": "00:00-23:59",
                "created_at": "2026-11-01",
            }
        ],
    }
    (home / "accounts.yaml").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return config.load(home)


def seed_job_folder(
    pk_home: Path,
    job_id: str,
    *,
    source_path: Path | None = None,
    clip_index: int = 1,
    render_file: Path | None = None,
    render_path_override: str | None = None,
    edited: bool = True,
    captions_burned: bool = True,
    caption_preset: str | None = None,
    extra_output_fields: dict[str, Any] | None = None,
    payload_bytes: int = 0,
    age_hours: float | None = None,
    now: datetime = NOW,
) -> Path:
    """Create `<pk_home>/jobs/<job_id>` with ingest.json, render.json, and optional files."""
    job_dir = pk_home / "jobs" / job_id
    (job_dir / "clips").mkdir(parents=True, exist_ok=True)

    if source_path is not None:
        (job_dir / "ingest.json").write_text(
            json.dumps({"media_path": str(source_path), "job_id": job_id}),
            encoding="utf-8",
        )

    out_path_str: str | None = render_path_override
    if out_path_str is None and render_file is not None:
        out_path_str = str(render_file)

    output_entry: dict[str, Any] = {
        "clip": clip_index,
        "clip_index": clip_index,
        "edited": edited,
        "captions_burned": captions_burned,
        "cap_dialogue_count": 6,
        "qc": {"ok": True},
    }
    if out_path_str is not None:
        output_entry["path"] = out_path_str
    if caption_preset is not None:
        output_entry["caption_preset"] = caption_preset
    if extra_output_fields:
        output_entry.update(extra_output_fields)

    (job_dir / "render.json").write_text(
        json.dumps({"job_id": job_id, "captions_burned": captions_burned, "outputs": [output_entry]}),
        encoding="utf-8",
    )
    (job_dir / "score.json").write_text(
        json.dumps({"job_id": job_id, "clips": [{"clip": clip_index, "summary": "Sharp moment", "mode": "spoken"}]}),
        encoding="utf-8",
    )
    if payload_bytes > 0:
        (job_dir / "payload.bin").write_bytes(b"\x5a" * payload_bytes)
    if age_hours is not None:
        age_tree(job_dir, age_hours, now)
    return job_dir


def seed_clip_row(
    conn: Any,
    cfg: Any,
    *,
    clip_id: str,
    campaign_id: str,
    source_path: Path,
    source_sha: str,
    clip_path: Path,
    job_id: str | None = None,
    clip_index: int | None = None,
    status: str = "ready",
    campaign_status: str = "joined",
    score: float = 82.0,
    duration_s: float = 18.0,
    phash: str = "0123456789abcdef",
    created_at: datetime | None = None,
    caption_text: str = "Great podcast insight",
    exact_caption: str = "",
    hashtags: list[str] | None = None,
    title: str = "Great insight",
    held: bool = False,
    hold_at: datetime | None = None,
    write_evidence: bool = True,
    write_cover: bool = False,
    record_bot_job: bool = True,
) -> Any:
    """Insert campaign, source, and clip rows into state.db."""
    from autoclip import db, exactcaption
    from autoclip.types import ClipRecord, Source
    from conftest import make_campaign

    camp = make_campaign(
        id=campaign_id,
        platforms=["instagram"],
        cpm_by_platform={"instagram": 4.0},
        ends_at="2027-06-01T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    if conn.execute("SELECT 1 FROM campaigns WHERE id=?", (campaign_id,)).fetchone() is None:
        db.save_campaign(conn, camp, status=campaign_status)
    else:
        conn.execute("UPDATE campaigns SET status=? WHERE id=?", (campaign_status, campaign_id))
    if conn.execute("SELECT 1 FROM sources WHERE sha256=?", (source_sha,)).fetchone() is None:
        db.save_source(conn, Source(sha256=source_sha, campaign_id=campaign_id, path=str(source_path)))

    eff_status = "excluded" if held else status
    rec = ClipRecord(
        id=clip_id,
        campaign_id=campaign_id,
        source_sha256=source_sha,
        path=str(clip_path),
        duration_s=duration_s,
        score=score,
        best_platform="instagram",
        originality=["card", "captions"],
        caption_text=caption_text,
        hashtags=hashtags if hashtags is not None else ["#podcast", "#clips", "#creator"],
        title=title,
        phash=phash,
        job_id=job_id,
        clip_index=clip_index,
    )
    db.save_clip(conn, rec, status=eff_status)
    if exact_caption:
        exactcaption.set(conn, clip_id, exact_caption, title)
    if created_at is not None:
        conn.execute("UPDATE clips SET created_at=? WHERE id=?", (created_at.isoformat(), clip_id))
    if held:
        ht = (hold_at or NOW).isoformat()
        db.kv_set(conn, f"clip_hold:{clip_id}", json.dumps({"ts": ht}))
    if record_bot_job and job_id:
        db.record_bot_job(conn, job_id)
    conn.commit()

    if write_evidence:
        ev_path = clip_path.with_suffix(".evidence.json")
        ev_path.write_text(
            json.dumps({
                "clip_id": clip_id,
                "campaign_id": campaign_id,
                "source_sha256": source_sha,
                "provenance_note": "keep-this-provenance",
                "duration_s": duration_s,
                "phash": phash,
                "layers": [{"name": "captions", "adds_info": True}, {"name": "card", "adds_info": True}],
            }, indent=2),
            encoding="utf-8",
        )
    if write_cover:
        clip_path.with_suffix(".cover.jpg").write_bytes(b"stale-jpeg-bytes")
    return rec
