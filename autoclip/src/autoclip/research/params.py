"""Tunable numbers of the research module (docs/RESEARCH.md section 4). Read them through params(cfg), never inline."""

from __future__ import annotations

import copy
from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "every_h": None,  # None means cfg.scout_every_h
    "channel_scan_n": 30,
    "channel_popular_n": 25,
    "channel_playlists_n": 10,
    "channel_playlist_videos_n": 6,
    "detail_top_k": 12,
    "min_source_duration_s": 300,
    "min_source_views": 1000,
    "min_ratio": 1.5,
    "baseline_n": 20,
    "baseline_min_n": 5,
    "baseline_age_h": [72, 2160],
    "baseline_floor_vph": 2.0,
    "age_floor_h": 2.0,
    "recency_free_h": 72,
    "recency_half_life_h": 336,
    "evergreen_min_views": 100000,
    "evergreen_scale": 6.0,
    "evergreen_free_days": 180,
    "evergreen_half_life_days": 3650,
    "evergreen_floor_w": 0.75,
    "like_ratio_baseline": 0.04,
    "like_ratio_bonus_max": 8.0,
    "heatmap_peak_bonus_max": 6.0,
    "viral_shorts_match_bonus_max": 8.0,
    "length_full_s": 900,
    "mid_length_w": 0.8,
    "rising_window_h": [6, 72],
    "rising_min_momentum": 1.5,
    "rising_weight": 1.25,
    "low_conf_weight": 0.6,
    "per_campaign_sources": 10,
    "per_campaign_refs": 10,
    "ref_max_followers": None,
    "ref_viral_views": 100000,
    "ref_follower_floor": 100,
    "ref_min_views": 5000,
    "ref_min_perf": 3.0,
    "ref_max_duration_s": 90,
    "ref_max_age_d": 60,
    "ref_free_days": 14,
    "ref_half_life_d": 30,
    "ref_queries": 6,
    "ref_per_query": 15,
    "cache_ttl_s": {"flat": 10800, "detail": 43200, "search": 43200, "channel": 86400},
    "max_stale_h": 72,
    "min_interval_s": 3.0,
    "max_requests_per_run": 120,
    "per_campaign_requests": 25,
    "cooldown_h": [2, 4, 8, 16, 24],
    "expire_after_h": 168,
    "api_daily_units": 2000,
    "allowed_sources": {},
    "watch_accounts": [],
}

EPS = 1e-9  # float slack on inclusive thresholds


def params(cfg: Any = None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """DEFAULTS merged with `settings.research` of a Config (or a plain dict of overrides). A bad value for a key
    falls back to the default for that key; nothing here raises."""
    out = copy.deepcopy(DEFAULTS)
    raw: Any = None
    if isinstance(cfg, dict):
        raw = cfg
    elif cfg is not None:
        raw = (getattr(cfg, "settings", None) or {}).get("research")
        if out["every_h"] is None:
            try:
                out["every_h"] = float(getattr(cfg, "scout_every_h", 6.0))
            except (TypeError, ValueError):
                out["every_h"] = 6.0
    for source in (raw, overrides):
        if not isinstance(source, dict):
            continue
        for k, v in source.items():
            if k not in out:
                continue
            if k == "cache_ttl_s" and isinstance(v, dict):
                out[k].update({str(a): b for a, b in v.items()})
            elif isinstance(out[k], bool):
                out[k] = bool(v)
            elif v is None:
                continue
            elif isinstance(out[k], dict):
                if isinstance(v, dict):
                    out[k] = dict(v)
            elif isinstance(out[k], list):
                if isinstance(v, (list, tuple)):
                    out[k] = list(v)
            else:
                try:
                    out[k] = type(out[k])(v) if out[k] is not None else v
                except (TypeError, ValueError):
                    pass
    if out["every_h"] is None:
        out["every_h"] = 6.0
    return out
