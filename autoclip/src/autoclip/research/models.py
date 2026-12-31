"""Dataclasses of the research module (docs/RESEARCH.md section 11). All times are timezone-aware UTC datetimes."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_ts(v: Any) -> datetime | None:
    """ISO 8601 text (with Z or an offset), epoch seconds or a datetime -> aware UTC datetime, else None."""
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(float(v), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Moment:
    start_s: int
    end_s: int
    weight: float
    origin: str = "heatmap"  # heatmap | chapter | reference
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"start_s": int(self.start_s), "end_s": int(self.end_s), "weight": float(self.weight),
                "origin": self.origin, "note": self.note}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Moment":
        return cls(int(d.get("start_s", 0)), int(d.get("end_s", 0)), float(d.get("weight", 0.0)),
                   str(d.get("origin", "heatmap")), str(d.get("note", "")))


@dataclass
class VideoMeta:
    id: str
    url: str = ""
    title: str = ""
    channel_id: str = ""
    channel: str = ""
    duration_s: float = 0.0
    view_count: int | None = None
    upload_ts: datetime | None = None
    observed_at: datetime | None = None
    platform: str = "youtube"
    availability: str = "public"
    language: str | None = None
    age_limit: int = 0
    followers: int | None = None
    chapters: list[dict[str, Any]] = field(default_factory=list)
    heatmap: list[dict[str, Any]] = field(default_factory=list)
    description: str = ""
    thumbnail: str = ""
    live_status: str = ""
    handle: str = ""  # uploader handle without the @, lowercase (extra: yt-dlp uploader_id)
    like_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["upload_ts"] = iso_z(self.upload_ts)
        d["observed_at"] = iso_z(self.observed_at)
        return d


@dataclass
class ScoreParts:
    score: float = 0.0
    vel: float = 0.0
    recency_w: float = 1.0
    length_w: float = 1.0
    rising_w: float = 1.0
    conf_w: float = 1.0
    ratio: float = 0.0  # kind source: velocity ratio; kind reference: perf (views / followers)
    vph: float | None = None
    baseline: float | None = None
    baseline_n: int = 0
    momentum: float | None = None
    reject: str | None = None  # reason code when a rule failed (reference scoring), else None
    recent_velocity_score: float = 0.0
    evergreen_iconic_score: float = 0.0
    like_ratio: float | None = None
    like_ratio_bonus: float = 0.0
    heatmap_peaks: int = 0
    heatmap_max_intensity: float = 0.0
    heatmap_peak_bonus: float = 0.0
    viral_shorts_matches: int = 0
    viral_shorts_match_bonus: float = 0.0
    perf: float | None = None  # kind reference only

    def __bool__(self) -> bool:  # a rejected ScoreParts is falsy
        return self.reject is None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class Suggestion:
    id: str
    campaign_id: str
    kind: str
    source_url: str
    platform: str = "youtube"
    title: str = ""
    channel_name: str = ""
    channel_id: str = ""
    thumbnail: str = ""
    score: float = 0.0
    reason: str = ""
    moments: list[Moment] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    related_source_url: str | None = None
    status: str = "new"
    stale: int = 0
    run_id: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def url(self) -> str:
        return self.source_url

    @property
    def channel(self) -> str:
        return self.channel_name

    @property
    def requires_join(self) -> bool:
        return bool(self.metrics.get("requires_join"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "campaign_id": self.campaign_id, "kind": self.kind, "url": self.source_url,
            "platform": self.platform, "title": self.title, "channel": self.channel_name,
            "channel_id": self.channel_id, "thumbnail": self.thumbnail, "score": self.score, "reason": self.reason,
            "moments": [m.to_dict() for m in self.moments], "metrics": self.metrics,
            "related_source_url": self.related_source_url, "status": self.status, "stale": bool(self.stale),
            "run_id": self.run_id, "created_at": self.created_at, "updated_at": self.updated_at,
        }


@dataclass
class ResearchResult:
    run_id: str = ""
    status: str = "ok"  # ok | partial | rate_limited | error | busy | disabled
    started_at: datetime | None = None
    finished_at: datetime | None = None
    campaigns_considered: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    new: int = 0
    updated: int = 0
    expired: int = 0
    requests: int = 0
    cache_hits: int = 0
    rate_limited_hosts: list[str] = field(default_factory=list)
    suggestions: list[Suggestion] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "status": self.status, "started_at": iso_z(self.started_at),
            "finished_at": iso_z(self.finished_at), "campaigns_considered": self.campaigns_considered,
            "skipped": dict(self.skipped), "new": self.new, "updated": self.updated, "expired": self.expired,
            "requests": self.requests, "cache_hits": self.cache_hits,
            "rate_limited_hosts": list(self.rate_limited_hosts), "stats": self.stats,
            "suggestions": [s.to_dict() for s in self.suggestions],
        }


@dataclass
class QueueResult:
    id: str
    already_queued: bool
    mode: str
    campaign_id: str
    source_url: str
    hints_file: str
    moment_hints: list[dict[str, Any]] = field(default_factory=list)
    reference_hooks: list[str] = field(default_factory=list)
    requested_id: str | None = None  # the id asked for; differs from `id` when a reference queued its related source

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class ReferenceReupload(Exception):
    """A reference (proof) clip was handed to a download or clip path. Never allowed (HC-1)."""


class BadState(Exception):
    """An illegal suggestion status transition (docs/RESEARCH.md 8.4)."""


class ReferenceNotQueueable(Exception):
    """A reference row with no related source cannot be queued."""


class CampaignNotEligible(Exception):
    """The campaign is gated, done, ended, not live or unknown."""


class UnknownSuggestion(Exception):
    """No suggestion with that id."""
