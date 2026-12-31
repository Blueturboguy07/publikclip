"""Immutable Holdout Evaluator for the RSI engine (ZERO reward hacking).

This module is strictly outside any EVOLVE-BLOCK: candidate recipes cannot
modify its scoring rules, thresholds, or Pareto aggregation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
import subprocess
from typing import Any

from ..render import ffmpeg_bin

MIN_TARGET_FPS = 30.0
MIN_FPS_TOLERANCE = 29.5
MIN_VIDEO_BITRATE_KBPS = 4000.0
TARGET_WIDTH = 1080
TARGET_HEIGHT = 1920
VIRAL_BREAKOUT_VIEWS = 1000

_ROBOTIC_THIRD_PERSON_RE = re.compile(
    r"^\s*(?:"
    r"the\s+(?:speaker|streamer|host|guest|creator|group|players?|podcast(?:er)?|"
    r"founder|narrator|person|man|woman|guy|girl|video|clip)\b"
    r"|in\s+this\s+(?:clip|video)\b"
    r"|here\s+(?:the\s+)?(?:speaker|streamer|host|guest|group|players?)\b"
    r"|this\s+(?:clip|video)\s+(?:shows|features|captures)\b"
    r")",
    re.IGNORECASE,
)

_META_LEAK_RE = re.compile(
    r"(?:^\s*(?:title|caption|hook)\s*:|\bhere\s+is\s+(?:a|the)\s+(?:title|caption|hook)\b)",
    re.IGNORECASE,
)

_DANGLING_END_WORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "nor", "so", "yet",
        "because", "while", "when", "where", "if", "unless", "until", "than",
        "that", "which", "who", "whom", "whose",
        "to", "for", "of", "in", "on", "at", "by", "with", "from", "into", "about", "as",
        "is", "are", "was", "were", "be", "been", "being",
        "my", "your", "his", "her", "its", "our", "their", "this", "these", "those",
    }
)


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return round(max(0.0, min(1.0, float(value))), 6)


def _parse_rate(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v = float(raw)
        return v if math.isfinite(v) and v > 0 else None
    text = str(raw).strip()
    if not text or text in {"0/0", "0", "N/A"}:
        return None
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            d = float(den)
            if d == 0.0:
                return None
            v = float(num) / d
        else:
            v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) and v > 0 else None


def _default_ffprobe(mp4_path: str | Path) -> dict[str, Any]:
    path = Path(mp4_path)
    if not path.exists():
        return {}
    proc = subprocess.run(
        [
            ffmpeg_bin.ffprobe(),
            "-v", "error",
            "-show_streams",
            "-show_format",
            "-print_format", "json",
            str(path),
        ],
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


@dataclass(frozen=True)
class ArtifactEval:
    tech_score: float
    editorial_score: float
    score: float
    fps: float | None
    video_bitrate_kbps: float | None
    width: int | None
    height: int | None
    has_audio: bool
    subtitle_qc_passed: bool | None
    tech_issues: list[str] = field(default_factory=list)
    editorial_issues: list[str] = field(default_factory=list)
    passed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PerformanceEval:
    sample_size: int
    view_rank: float
    breakout_rate: float
    zero_view_rate: float
    zero_view_penalty: float
    watch_ratio_proxy: float
    total_views: int
    total_payout_usd: float
    cold_start_mode: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParetoScore:
    view_rank: float
    breakout_rate: float
    tech_qc: float
    editorial_qc: float
    scalar: float

    def as_vector(self) -> tuple[float, float, float, float]:
        return (self.view_rank, self.breakout_rate, self.tech_qc, self.editorial_qc)

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParetoScore":
        vr = _clamp01(float(data.get("view_rank", 0.0)))
        br = _clamp01(float(data.get("breakout_rate", 0.0)))
        tq = _clamp01(float(data.get("tech_qc", 0.0)))
        eq = _clamp01(float(data.get("editorial_qc", 0.0)))
        sc = data.get("scalar")
        scalar = _clamp01(float(sc)) if sc is not None else _clamp01(0.35 * vr + 0.25 * br + 0.20 * tq + 0.20 * eq)
        return cls(view_rank=vr, breakout_rate=br, tech_qc=tq, editorial_qc=eq, scalar=scalar)


def evaluate_editorial_text(title: str = "", caption: str = "") -> tuple[float, list[str]]:
    """Score editorial title/caption quality strictly against clinical leads and truncated endings."""
    issues: list[str] = []
    primary = (title or "").strip()
    secondary = (caption or "").strip()
    text = primary or secondary
    if not text:
        return 0.1, ["empty_title"]

    score = 1.0
    if _ROBOTIC_THIRD_PERSON_RE.search(text):
        issues.append("robotic_third_person_lead")
        score -= 0.45
    if _META_LEAK_RE.search(text):
        issues.append("meta_leak")
        score -= 0.35

    # Strip trailing hashtags when checking if the spoken sentence itself was truncated mid-thought.
    prose = re.sub(r"(?:\s+#\w+)+\s*$", "", text).strip()
    if not prose:
        issues.append("hashtags_only")
        score -= 0.40
    else:
        if prose.endswith(("...", "\u2026", ",", ";", ":", "-", "\u2013", "\u2014")):
            issues.append("dangling_truncated_ending")
            score -= 0.45
        else:
            words = re.findall(r"[A-Za-z0-9']+", prose)
            if len(words) < 3:
                issues.append("title_too_short")
                score -= 0.25
            elif words[-1].lower() in _DANGLING_END_WORDS and not prose.endswith((".", "!", "?")):
                issues.append("dangling_truncated_ending")
                score -= 0.45
        if len(prose) > 140:
            issues.append("title_too_long")
            score -= 0.15

    # If a separate caption is also supplied, catch robotic third-person leaks there too.
    if primary and secondary and _ROBOTIC_THIRD_PERSON_RE.search(secondary):
        if "robotic_third_person_lead" not in issues:
            issues.append("robotic_third_person_lead")
            score -= 0.25

    return _clamp01(score), issues


def evaluate_clip_artifact(
    mp4_path: str | Path | None,
    *,
    title: str = "",
    caption: str = "",
    subtitle_qc_passed: bool | None = None,
    ffprobe_fn: Callable[[str | Path], Mapping[str, Any]] | None = None,
) -> ArtifactEval:
    """Evaluate real MP4 technical quality + editorial title quality with immutable rules."""
    probe_data: Mapping[str, Any] = {}
    if mp4_path is not None:
        probe_callable = ffprobe_fn or _default_ffprobe
        try:
            probe_data = probe_callable(mp4_path) or {}
        except Exception:
            probe_data = {}

    streams = probe_data.get("streams") if isinstance(probe_data, Mapping) else None
    fmt = probe_data.get("format") if isinstance(probe_data, Mapping) else None
    streams_list = list(streams) if isinstance(streams, Sequence) else []

    video = next((s for s in streams_list if isinstance(s, Mapping) and s.get("codec_type") == "video"), None)
    audio = next((s for s in streams_list if isinstance(s, Mapping) and s.get("codec_type") == "audio"), None)

    fps: float | None = None
    width: int | None = None
    height: int | None = None
    bitrate_kbps: float | None = None
    has_audio = audio is not None

    if video is not None:
        fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
        if fps is None and "fps" in video:
            fps = _parse_rate(video.get("fps"))
        try:
            width = int(video["width"]) if video.get("width") is not None else None
            height = int(video["height"]) if video.get("height") is not None else None
        except (TypeError, ValueError):
            width, height = None, None
        raw_br = video.get("bit_rate")
        if raw_br is None and isinstance(fmt, Mapping):
            raw_br = fmt.get("bit_rate")
        try:
            if raw_br is not None:
                br_val = float(raw_br)
                bitrate_kbps = br_val / 1000.0 if br_val > 100_000 else br_val
        except (TypeError, ValueError):
            bitrate_kbps = None
    elif isinstance(probe_data, Mapping) and any(k in probe_data for k in ("fps", "width", "height", "video_bitrate_kbps")):
        # Flat synthetic probe dict support (useful in lightweight offline evaluations/tests).
        fps = _parse_rate(probe_data.get("fps"))
        try:
            width = int(probe_data["width"]) if probe_data.get("width") is not None else None
            height = int(probe_data["height"]) if probe_data.get("height") is not None else None
        except (TypeError, ValueError):
            width, height = None, None
        try:
            if probe_data.get("video_bitrate_kbps") is not None:
                bitrate_kbps = float(probe_data["video_bitrate_kbps"])
        except (TypeError, ValueError):
            bitrate_kbps = None
        if "has_audio" in probe_data:
            has_audio = bool(probe_data["has_audio"])

    tech_issues: list[str] = []
    tech_points = 0.0

    # 1. FPS >= 30 (weight 0.35)
    if fps is not None and fps >= MIN_FPS_TOLERANCE:
        tech_points += 0.35
    else:
        tech_issues.append("low_fps" if fps is not None else "missing_fps")
        if fps is not None and fps > 0:
            tech_points += 0.35 * max(0.0, min(0.5, (fps / MIN_TARGET_FPS) * 0.5))

    # 2. Video bitrate >= 4000 kbps (weight 0.25)
    if bitrate_kbps is not None and bitrate_kbps >= MIN_VIDEO_BITRATE_KBPS:
        tech_points += 0.25
    else:
        tech_issues.append("low_bitrate" if bitrate_kbps is not None else "missing_bitrate")
        if bitrate_kbps is not None and bitrate_kbps > 0:
            tech_points += 0.25 * max(0.0, min(0.6, bitrate_kbps / MIN_VIDEO_BITRATE_KBPS))

    # 3. Exact vertical 1080x1920 resolution (weight 0.20)
    if width == TARGET_WIDTH and height == TARGET_HEIGHT:
        tech_points += 0.20
    else:
        tech_issues.append("wrong_resolution")

    # 4. Audio stream present (weight 0.20)
    if has_audio:
        tech_points += 0.20
    else:
        tech_issues.append("missing_audio")

    # 5. Optional subtitle QC check
    if subtitle_qc_passed is False:
        tech_issues.append("subtitle_qc_failed")
        tech_points *= 0.65

    tech_score = _clamp01(tech_points)
    editorial_score, editorial_issues = evaluate_editorial_text(title=title, caption=caption)
    combined = _clamp01(0.55 * tech_score + 0.45 * editorial_score)
    passed = (
        not tech_issues
        and not editorial_issues
        and tech_score >= 0.85
        and editorial_score >= 0.75
    )
    return ArtifactEval(
        tech_score=tech_score,
        editorial_score=editorial_score,
        score=combined,
        fps=round(fps, 3) if fps is not None else None,
        video_bitrate_kbps=round(bitrate_kbps, 1) if bitrate_kbps is not None else None,
        width=width,
        height=height,
        has_audio=has_audio,
        subtitle_qc_passed=subtitle_qc_passed,
        tech_issues=tech_issues,
        editorial_issues=editorial_issues,
        passed=passed,
    )


def _watch_ratio_of(post: Mapping[str, Any]) -> float:
    for key in ("watch_ratio", "avg_watch_ratio"):
        if post.get(key) is not None:
            try:
                return _clamp01(float(post[key]))
            except (TypeError, ValueError):
                pass
    if post.get("avg_percentage_viewed") is not None:
        try:
            pct = float(post["avg_percentage_viewed"])
            return _clamp01(pct / 100.0 if pct > 1.5 else pct)
        except (TypeError, ValueError):
            pass
    if post.get("avg_watch_s") is not None and post.get("duration_s"):
        try:
            dur = float(post["duration_s"])
            if dur > 0:
                return _clamp01(float(post["avg_watch_s"]) / dur)
        except (TypeError, ValueError):
            pass
    views = max(0.0, float(post.get("views") or 0.0))
    if views <= 0.0:
        return 0.0
    likes = max(0.0, float(post.get("likes") or 0.0))
    comments = max(0.0, float(post.get("comments") or 0.0))
    shares = max(0.0, float(post.get("shares") or 0.0))
    engagement = (likes + 3.0 * comments + 5.0 * shares) / views
    if engagement > 0.0:
        return _clamp01(min(1.0, engagement / 0.12))
    # Fallback proxy when only view count is logged: smooth log scale capped at 0.65
    return _clamp01(0.65 * min(1.0, math.log1p(views) / math.log1p(5000.0)))


def evaluate_performance_history(posts: Sequence[Mapping[str, Any]]) -> PerformanceEval:
    """Compute view-driven performance metrics that work immediately even when payout == $0."""
    items = [p for p in posts if isinstance(p, Mapping)]
    n = len(items)
    if n == 0:
        return PerformanceEval(
            sample_size=0,
            view_rank=0.0,
            breakout_rate=0.0,
            zero_view_rate=0.0,
            zero_view_penalty=0.0,
            watch_ratio_proxy=0.0,
            total_views=0,
            total_payout_usd=0.0,
            cold_start_mode=True,
        )

    views_list = [max(0, int(float(p.get("views") or 0))) for p in items]
    payouts = [max(0.0, float(p.get("payout_usd") or p.get("earnings_usd") or 0.0)) for p in items]
    total_views = sum(views_list)
    total_payout = round(sum(payouts), 4)
    breakout_rate = _clamp01(sum(1 for v in views_list if v >= VIRAL_BREAKOUT_VIEWS) / n)
    zero_view_rate = _clamp01(sum(1 for v in views_list if v <= 0) / n)
    zero_view_penalty = zero_view_rate

    # Group views per account to compute within-account view-rank percentiles.
    by_account: dict[str, list[int]] = {}
    for p, v in zip(items, views_list):
        acct = str(p.get("account_id") or p.get("account") or "default")
        by_account.setdefault(acct, []).append(v)

    per_post_ranks: list[float] = []
    for p, v in zip(items, views_list):
        acct = str(p.get("account_id") or p.get("account") or "default")
        hist = p.get("account_history_views")
        if isinstance(hist, Sequence) and not isinstance(hist, (str, bytes)) and len(hist) > 0:
            ref = [max(0, int(float(x or 0))) for x in hist]
            below = sum(1 for x in ref if x < v)
            equal = sum(1 for x in ref if x == v)
            emp_pct = (below + 0.5 * equal) / len(ref)
            per_post_ranks.append(0.0 if v <= 0 else emp_pct)
        elif p.get("account_median_views") is not None and float(p.get("account_median_views") or 0) > 0:
            med = float(p["account_median_views"])
            ratio = math.log1p(v) / max(1e-6, math.log1p(med * 3.0))
            per_post_ranks.append(0.0 if v <= 0 else min(1.0, ratio))
        else:
            # Blend within-account percentile with log-view magnitude so higher-view cohorts
            # strictly outrank near-zero cohorts even when no external baseline is provided.
            acct_views = by_account[acct]
            below = sum(1 for x in acct_views if x < v)
            equal = sum(1 for x in acct_views if x == v)
            intra_pct = (below + 0.5 * equal) / len(acct_views)
            mag = min(1.0, math.log1p(v) / math.log1p(5000.0))
            per_post_ranks.append(0.0 if v <= 0 else (0.35 * intra_pct + 0.65 * mag))

    view_rank = _clamp01(sum(per_post_ranks) / n)
    watch_ratio = _clamp01(sum(_watch_ratio_of(p) for p in items) / n)

    return PerformanceEval(
        sample_size=n,
        view_rank=view_rank,
        breakout_rate=breakout_rate,
        zero_view_rate=zero_view_rate,
        zero_view_penalty=zero_view_penalty,
        watch_ratio_proxy=watch_ratio,
        total_views=total_views,
        total_payout_usd=total_payout,
        cold_start_mode=total_payout <= 0.0,
    )


def composite_pareto_vector(
    perf: PerformanceEval,
    tech_score: float,
    editorial_score: float,
) -> ParetoScore:
    """Build 4D Pareto vector (view_rank, breakout_rate, tech_qc, editorial_qc) + scalar tie-breaker."""
    # Apply explicit zero-view failure penalty and watch-ratio signal into view_rank dimension.
    adj_view_rank = _clamp01(
        perf.view_rank * (1.0 - 0.5 * perf.zero_view_penalty)
        + 0.10 * perf.watch_ratio_proxy * (1.0 - perf.zero_view_penalty)
    )
    br = _clamp01(perf.breakout_rate)
    tq = _clamp01(tech_score)
    eq = _clamp01(editorial_score)
    scalar = _clamp01(0.35 * adj_view_rank + 0.25 * br + 0.20 * tq + 0.20 * eq)
    return ParetoScore(
        view_rank=adj_view_rank,
        breakout_rate=br,
        tech_qc=tq,
        editorial_qc=eq,
        scalar=scalar,
    )
