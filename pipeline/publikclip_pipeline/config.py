"""Paths and settings.

Everything lives under PUBLIKCLIP_HOME (default ~/.publikclip):

    ~/.publikclip/
      db.sqlite3          job + stage bookkeeping
      bin/                managed binaries (yt-dlp)
      models/             downloaded model weights
      jobs/<job_id>/      per-job artifacts (media, audio, stage checkpoints)
      secrets.json        own keys (0600): Gemini, Pexels, Freesound, Jamendo
      publik-status.json  publik API balance line, written after every call

The publik key is not here: the app's publik module keeps it in the publik
credential file (publik_shared_file()). The desktop shell and the CLI both
use the same resolution (PUBLIKCLIP_HOME, else ~/.publikclip), so
secrets.json written by the app is what the pipeline reads. Artifacts on disk are the source of truth — the DB only records
what should exist so a stage can decide whether to skip itself on resume.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


def home_dir() -> Path:
    return Path(os.environ.get("PUBLIKCLIP_HOME", str(Path.home() / ".publikclip")))


def jobs_dir() -> Path:
    return home_dir() / "jobs"


def bin_dir() -> Path:
    return home_dir() / "bin"


def models_dir() -> Path:
    return home_dir() / "models"


def db_path() -> Path:
    return home_dir() / "db.sqlite3"


def publik_status_path() -> Path:
    return home_dir() / "publik-status.json"


def business_context_path() -> Path:
    return home_dir() / "business_context.json"


def publik_shared_file() -> Path:
    """The per-app credential file publik's convention names — read-only
    here, a last fallback; this app's own store is secrets.json."""
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "publik" / "apps"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "publik" / "apps"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "publik" / "apps"
    return base / "publikclip.json"


def ensure_home() -> Path:
    root = home_dir()
    for d in (root, jobs_dir(), bin_dir(), models_dir()):
        d.mkdir(parents=True, exist_ok=True)
    return root


# Hard per-attempt network timeouts (seconds). A blackholed connection must
# never freeze the pipeline — every subprocess/network call takes one of these.
HTTP_TIMEOUT = 60.0
SUBPROCESS_INACTIVITY_TIMEOUT = 120.0  # kill if no output for this long
PROBE_TIMEOUT = 60.0

# Ingest
MAX_HEIGHT = 1080
AUDIO_SR = 16_000  # analysis sample rate; every M1 model consumes this wav


@dataclass
class CameraSettings:
    """User-facing camera preset knobs (locked decision #7: exposed options)."""

    # 'cut' = hard cut on speaker change (default), 'pan' = eased pan between
    # speakers, 'locked' = static crop on the dominant face.
    speaker_change: str = "cut"
    pan_duration_s: float = 0.6
    deadzone_frac: float = 0.05  # ignore drift below this fraction of width
    punch_in: bool = True
    punch_in_sensitivity: float = 1.0  # scales event/energy trigger thresholds
    zoom_lock_per_scene: bool = True


@dataclass
class Settings:
    """Per-job settings snapshot. Serialized into the job dir at creation so a
    resumed job never silently picks up changed defaults."""

    camera: CameraSettings = field(default_factory=CameraSettings)
    lufs_target: float = -14.0  # decision #8: configurable per destination
    true_peak_db: float = -1.0
    # 'publik' (publik API, default) | 'gemini' (your own key) | 'ollama' (local) | 'claude' (subscription CLI) | 'gemini-cli' (Vertex CLI)
    llm_mode: str = "publik"
    caption_preset: str = "classic"
    mask_swears: bool = True
    # jrgillick laughter specialist: 10 ms precision but ~300k CPU forward
    # passes on an hour-plus source. OFF by default — PANNs' AudioSet
    # laughter classes cover the bus at 320 ms resolution for a fraction of
    # the compute; flip on for the two-detector agreement boost.
    laughter_specialist: bool = False
    # 'default' = stock behaviour; 'autoclip' = the autonomous clipping profile
    # (hook rules, length buckets, originality layer, loop ending, pre-publish
    # score). `autoclip` holds that profile's options (autoclip_profile.options).
    profile: str = "default"
    autoclip: dict = field(default_factory=dict)
    # Research moment hints [{start_s, end_s, weight}] (RESEARCH.md 7.3); empty = none.
    moment_hints: list = field(default_factory=list)

    def to_json(self) -> dict:
        out = {
            "camera": self.camera.__dict__.copy(),
            "lufs_target": self.lufs_target,
            "true_peak_db": self.true_peak_db,
            "llm_mode": self.llm_mode,
            "caption_preset": self.caption_preset,
            "laughter_specialist": self.laughter_specialist,
        }
        if self.profile != "default":
            # Only written for a non-default profile, so stock job settings
            # stay byte-for-byte what they always were.
            out["profile"] = self.profile
            out["autoclip"] = dict(self.autoclip)
        if self.moment_hints:
            # Only written when present, so stock job settings stay byte-for-byte the same.
            out["moment_hints"] = [dict(h) if isinstance(h, dict) else h for h in self.moment_hints]
        if not self.mask_swears:
            out["mask_swears"] = False  # only written when turned off, for the same reason
        return out

    @classmethod
    def from_json(cls, data: dict) -> "Settings":
        cam = CameraSettings(**data.get("camera", {}))
        return cls(
            camera=cam,
            lufs_target=data.get("lufs_target", -14.0),
            true_peak_db=data.get("true_peak_db", -1.0),
            llm_mode=data.get("llm_mode", "publik"),
            caption_preset=data.get("caption_preset", "classic"),
            laughter_specialist=data.get("laughter_specialist", False),
            profile=data.get("profile", "default"),
            autoclip=dict(data.get("autoclip") or {}),
            moment_hints=list(data.get("moment_hints") or []),
            mask_swears=data.get("mask_swears") is not False,
        )
