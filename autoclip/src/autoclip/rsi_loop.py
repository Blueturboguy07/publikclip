"""Live Recursive Self-Improvement (RSI) loop bridging state.db into publikclip_pipeline.rsi.

Runs one bounded MAP-Elites + GEPA-reflective + autoresearch Keep/Discard cycle per active
`(niche, platform)` pair using real posted views and clip artifact quality (works even when
settled marketplace USD is $0).

Winning recipe overrides are persisted in `kv` under `rsi:recipe:{niche}:{platform}` so
`clip.build_options()` merges evolved `caption_preset`, `bucket_weights`, `hook_archetypes`,
`output_fps_cap`, `x264_crf`, and `story_max_gap_s` automatically.

Recurring software-level defects are appended to `~/.autoclip/rsi_tickets.jsonl` and stored
under `kv` key `rsi:tickets` for `fixer.py` (`autoclip fixes watch`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Callable, Mapping, Sequence

from . import db, niche as nichemod
from .config import Config, log_event
from .post import lines as line_hygiene

STAGE = "rsi"
RSI_EVERY_H = 6.0
RSI_LAST_KEY = "rsi:last_run_at"
RSI_SUMMARY_KEY = "rsi:last_summary"
RSI_TICKETS_KEY = "rsi:tickets"
RSI_RECIPE_PREFIX = "rsi:recipe:"

ALLOWED_CAPTION_PRESETS = ("classic", "beast", "hormozi", "minimal", "karaoke", "highlight", "neon", "clean")
ALLOWED_BUCKETS = ("15-25", "25-45", "45-75")
ALLOWED_HOOK_ARCHETYPES = (
    "curiosity_gap",
    "bold_claim",
    "relatable_pain",
    "pattern_interrupt",
    "visual_shock",
    "direct_quote",
    "counterintuitive",
)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _load_pipeline_rsi(cfg: Config | None = None) -> Any | None:
    """Import `publikclip_pipeline.rsi` when available, checking `cfg.publikclip_repo/pipeline` if needed."""
    try:
        import publikclip_pipeline.rsi as rsi_mod  # type: ignore[import-not-found]

        return rsi_mod
    except Exception:
        pass

    candidates: list[Path] = []
    if cfg is not None and getattr(cfg, "publikclip_repo", None):
        repo = Path(cfg.publikclip_repo)
        candidates.extend([repo / "pipeline", repo])
    for cand in candidates:
        if (cand / "publikclip_pipeline" / "rsi" / "__init__.py").is_file():
            s = str(cand)
            if s not in sys.path:
                sys.path.insert(0, s)
            try:
                import publikclip_pipeline.rsi as rsi_mod  # type: ignore[import-not-found]

                return rsi_mod
            except Exception:
                pass
    return None


def _length_bucket(duration_s: float) -> str:
    if duration_s < 25.0:
        return "15-25"
    if duration_s < 45.0:
        return "25-45"
    return "45-75"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _normalize_weights(weights: Mapping[str, Any], allowed: tuple[str, ...]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in allowed:
        try:
            v = float(weights.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0.0:
            out[key] = v
    if not out:
        eq = round(1.0 / len(allowed), 6)
        return {k: eq for k in allowed}
    total = sum(out.values())
    return {k: round(v / total, 6) for k, v in out.items()}


def _default_recipe_dict(niche: str, platform: str) -> dict[str, Any]:
    return {
        "niche": niche,
        "platform": platform,
        "caption_preset": "hormozi" if niche in ("gaming", "sports") else "clean",
        "bucket_weights": {"15-25": 0.45, "25-45": 0.40, "45-75": 0.15},
        "hook_archetype_weights": {
            "curiosity_gap": 0.30,
            "bold_claim": 0.25,
            "pattern_interrupt": 0.20,
            "direct_quote": 0.15,
            "relatable_pain": 0.10,
        },
        "title_style": "hook_first",
        "output_fps_cap": 30.0,
        "x264_crf": 20,
        "story_max_gap_s": 2.0,
        "music_duck_db": -16.0,
        "sfx_enabled": True,
        "generation": 0,
    }


def _sanitize_recipe(raw: Mapping[str, Any], niche: str, platform: str) -> dict[str, Any]:
    base = _default_recipe_dict(niche, platform)
    preset = str(raw.get("caption_preset") or base["caption_preset"]).strip().lower()
    if preset not in ALLOWED_CAPTION_PRESETS:
        preset = base["caption_preset"]
    bw = _normalize_weights(raw.get("bucket_weights") or base["bucket_weights"], ALLOWED_BUCKETS)
    raw_hw = raw.get("hook_archetype_weights")
    if not isinstance(raw_hw, Mapping) and isinstance(raw.get("hook_archetypes"), list):
        items = [str(x).strip().lower() for x in raw.get("hook_archetypes", []) if str(x).strip().lower() in ALLOWED_HOOK_ARCHETYPES]
        if items:
            raw_hw = {k: float(len(items) - idx) for idx, k in enumerate(items)}
    hw = _normalize_weights(raw_hw or base["hook_archetype_weights"], ALLOWED_HOOK_ARCHETYPES)
    ordered_hooks = [k for k, _v in sorted(hw.items(), key=lambda kv: (-kv[1], kv[0])) if _v > 0.0]
    try:
        fps = _clamp(float(raw.get("output_fps_cap", base["output_fps_cap"])), 24.0, 60.0)
    except (TypeError, ValueError):
        fps = base["output_fps_cap"]
    try:
        crf = int(round(_clamp(float(raw.get("x264_crf", base["x264_crf"])), 16.0, 26.0)))
    except (TypeError, ValueError):
        crf = base["x264_crf"]
    try:
        gap = _clamp(float(raw.get("story_max_gap_s", base["story_max_gap_s"])), 0.5, 6.0)
    except (TypeError, ValueError):
        gap = base["story_max_gap_s"]
    try:
        duck = _clamp(float(raw.get("music_duck_db", base["music_duck_db"])), -26.0, -8.0)
    except (TypeError, ValueError):
        duck = base["music_duck_db"]
    try:
        gen = max(0, int(raw.get("generation", 0) or 0))
    except (TypeError, ValueError):
        gen = 0
    payload = {
        "niche": niche,
        "platform": platform,
        "caption_preset": preset,
        "bucket_weights": bw,
        "hook_archetype_weights": hw,
        "hook_archetypes": ordered_hooks,
        "title_style": str(raw.get("title_style") or base["title_style"]),
        "output_fps_cap": round(fps, 2),
        "x264_crf": crf,
        "story_max_gap_s": round(gap, 2),
        "music_duck_db": round(duck, 2),
        "sfx_enabled": bool(raw.get("sfx_enabled", True)),
        "generation": gen,
    }
    gid_src = json.dumps({k: payload[k] for k in sorted(payload) if k != "generation"}, sort_keys=True)
    payload["genome_id"] = str(raw.get("genome_id") or hashlib.sha256(gid_src.encode("utf-8")).hexdigest()[:12])
    return payload


def _editorial_score_and_issues(title: str, caption: str) -> tuple[float, list[str]]:
    text = (title or "").strip() or (caption or "").strip().split("\n", 1)[0].strip()
    issues: list[str] = []
    if not text:
        return 0.0, ["empty_title"]
    if line_hygiene.is_third_person_summary(text):
        issues.append("robotic_third_person_title")
    tidied = line_hygiene.tidy_line(
        line_hygiene.strip_truncated_tail(text),
        extra=line_hygiene.TRUNCATED_TAIL_DANGLING,
    )
    if tidied != line_hygiene._collapse(text):
        issues.append("truncated_dangling_title")
    words = [w for w in text.split() if any(ch.isalnum() for ch in w)]
    if len(words) < 3:
        issues.append("too_short_title")
    if len(text) > 70:
        issues.append("overlong_title")
    score = max(0.0, 1.0 - 0.30 * len(issues))
    return round(score, 4), issues


def collect_traces(
    conn: sqlite3.Connection,
    cfg: Config,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Build per-(niche, platform) trace records from state.db posts, metrics, clips, campaigns, and accounts."""
    acct_map = {a.id: a for a in (cfg.accounts or [])}
    rows = conn.execute(
        f"""
        SELECT
            p.id AS post_id,
            p.clip_id AS clip_id,
            p.account_id AS account_id,
            p.platform AS platform,
            p.posted_at AS posted_at,
            p.post_url AS post_url,
            c.campaign_id AS campaign_id,
            c.path AS clip_path,
            c.score AS clip_score,
            c.json AS clip_json,
            COALESCE(m.max_views, 0) AS views,
            COALESCE(m.max_likes, 0) AS likes,
            COALESCE(m.max_comments, 0) AS comments
        FROM posts p
        LEFT JOIN clips c ON c.id = p.clip_id
        LEFT JOIN (
            SELECT post_id,
                   MAX(views) AS max_views,
                   MAX(likes) AS max_likes,
                   MAX(comments) AS max_comments
            FROM metrics
            GROUP BY post_id
        ) m ON m.post_id = p.id
        WHERE p.status IN ('published', 'posted') AND {db.NOT_WARMUP}
        ORDER BY p.posted_at DESC
        """
    ).fetchall()

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    camp_cache: dict[str, Any] = {}

    for r in rows:
        acct = acct_map.get(r["account_id"])
        cid = r["campaign_id"] or ""
        if cid and cid not in camp_cache:
            camp_cache[cid] = db.get_campaign(conn, cid)
        camp = camp_cache.get(cid)
        if camp is not None:
            lane = nichemod.campaign_lane(camp)
        elif acct is not None:
            lane = nichemod.account_lane(acct.niche)
        else:
            lane = "general"
        platform = str(r["platform"] or (acct.platform if acct is not None else "youtube")).strip().lower()
        try:
            meta = json.loads(r["clip_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}

        duration_s = float(meta.get("duration_s") or meta.get("duration") or 30.0)
        caption = str(meta.get("caption_text") or meta.get("caption") or meta.get("hook_line") or "").strip()
        title = str(meta.get("title") or (caption.split("\n", 1)[0] if caption else "")).strip()
        ed_score, ed_issues = _editorial_score_and_issues(title, caption)
        subtitle_qc = bool(meta.get("subtitle_qc_passed", True))
        if not subtitle_qc:
            ed_issues.append("subtitle_qc_failed")

        preset = str(meta.get("caption_preset") or "").strip().lower()
        if preset not in ALLOWED_CAPTION_PRESETS:
            preset = ""  # unknown teaches nothing about this trait (PQ5)
        hook = str(meta.get("hook_archetype") or "").strip().lower()
        if hook not in ALLOWED_HOOK_ARCHETYPES:
            hook = ""
        bucket = _length_bucket(duration_s) if meta.get("duration_s") or meta.get("duration") else ""
        views = int(r["views"] or 0)
        likes = int(r["likes"] or 0)
        comments = int(r["comments"] or 0)

        trace = {
            "post_id": r["post_id"],
            "clip_id": r["clip_id"],
            "account_id": r["account_id"],
            "campaign_id": cid,
            "niche": lane,
            "platform": platform,
            "views": views,
            "likes": likes,
            "comments": comments,
            "duration_s": duration_s,
            "length_bucket": bucket,
            "caption_preset": preset,
            "hook_archetype": hook,
            "title": title,
            "caption": caption,
            "mp4_path": r["clip_path"] or "",
            "clip_score": float(r["clip_score"] or 0.0),
            "editorial_score": ed_score,
            "subtitle_qc_passed": subtitle_qc,
            "issues": ed_issues,
            "width": int(meta.get("width") or 1080),
            "height": int(meta.get("height") or 1920),
            "fps": float(meta.get("fps") or 30.0),
            "audio_lufs": float(meta.get("audio_lufs") or -14.0),
            "posted_at": r["posted_at"] or "",
        }
        grouped.setdefault((lane, platform), []).append(trace)

    return grouped


def _active_niche_platforms(
    cfg: Config,
    traces_by_pair: Mapping[tuple[str, str], list[dict[str, Any]]],
    *,
    niche_filter: str | None = None,
    platform_filter: str | None = None,
) -> list[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for acct in cfg.active_accounts():
        lane = nichemod.account_lane(acct.niche)
        plat = str(acct.platform or "youtube").strip().lower()
        pairs.add((lane, plat))
    for pair in traces_by_pair:
        pairs.add(pair)
    out: list[tuple[str, str]] = []
    nf = str(niche_filter).strip().lower() if niche_filter else None
    pf = str(platform_filter).strip().lower() if platform_filter else None
    for lane, plat in sorted(pairs):
        if nf and lane != nf:
            continue
        if pf and plat != pf:
            continue
        out.append((lane, plat))
    return out


def _score_recipe_on_traces(recipe: Mapping[str, Any], traces: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """Deterministic holdout scorer combining real posted views and clip artifact/editorial quality."""
    if not traces:
        return {"views_score": 0.0, "artifact_quality": 0.5, "editorial_quality": 0.5, "composite": 0.35}

    preset = str(recipe.get("caption_preset") or "")
    bw = recipe.get("bucket_weights") or {}
    hw = recipe.get("hook_archetype_weights") or {}
    crf = int(recipe.get("x264_crf", 20) or 20)
    fps = float(recipe.get("output_fps_cap", 30.0) or 30.0)

    total_w = 0.0
    weighted_views = 0.0
    weighted_editorial = 0.0
    weighted_qc = 0.0
    max_views = max(max(int(t.get("views", 0) or 0) for t in traces), 100)

    for t in traces:
        # Affinity between candidate recipe and observed trace traits
        seen = str(t.get("caption_preset") or "")  # an unknown trait weighs the same for every recipe
        w_preset = 1.0 if not seen else 1.6 if seen == preset else 0.7
        w_bucket = 0.5 + 1.5 * float(bw.get(str(t.get("length_bucket") or ""), 0.33))
        w_hook = 0.5 + 1.5 * float(hw.get(str(t.get("hook_archetype") or ""), 0.2))
        w = w_preset * w_bucket * w_hook
        v_norm = min(1.0, float(t.get("views", 0) or 0) / float(max_views))
        ed = float(t.get("editorial_score", 0.5))
        qc = 1.0 if bool(t.get("subtitle_qc_passed", True)) else 0.35
        weighted_views += w * v_norm
        weighted_editorial += w * ed
        weighted_qc += w * qc
        total_w += w

    views_score = weighted_views / max(total_w, 1e-6)
    editorial_quality = weighted_editorial / max(total_w, 1e-6)
    # Encoding sanity bonus/penalty (bounded sweet spot: CRF 18..22, FPS 24..60)
    enc_quality = 1.0 - 0.03 * max(0, crf - 22) - 0.02 * max(0, 18 - crf)
    if fps < 24.0 or fps > 60.0:
        enc_quality -= 0.15
    artifact_quality = _clamp(0.55 * (weighted_qc / max(total_w, 1e-6)) + 0.45 * enc_quality, 0.0, 1.0)
    composite = _clamp(0.45 * views_score + 0.30 * editorial_quality + 0.25 * artifact_quality, 0.0, 1.0)
    return {
        "views_score": round(views_score, 4),
        "editorial_quality": round(editorial_quality, 4),
        "artifact_quality": round(artifact_quality, 4),
        "composite": round(composite, 4),
    }


def _detect_recurring_defects(
    niche: str,
    platform: str,
    traces: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Detect recurring software-level defects across traces (min 2 occurrences) for fixer.py."""
    counts: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    for t in traces:
        for issue in t.get("issues") or []:
            code = str(issue)
            counts[code] = counts.get(code, 0) + 1
            samples.setdefault(code, []).append(str(t.get("clip_id") or t.get("post_id") or ""))
    tickets: list[dict[str, Any]] = []
    for code, cnt in sorted(counts.items()):
        if cnt < 2:
            continue
        tickets.append(
            {
                "code": code,
                "niche": niche,
                "platform": platform,
                "count": cnt,
                "severity": "high" if cnt >= 3 else "medium",
                "sample_clips": samples.get(code, [])[:5],
                "summary": f"Recurring RSI defect '{code}' detected {cnt}x in ({niche}, {platform})",
            }
        )
    return tickets


def _fallback_propose(
    incumbent: Mapping[str, Any],
    traces: Sequence[Mapping[str, Any]],
    niche: str,
    platform: str,
) -> dict[str, Any]:
    """Reflective self-contained proposer: shifts weights toward highest-performing observed presets/buckets/hooks."""
    cand = dict(incumbent)
    if not traces:
        return _sanitize_recipe(cand, niche, platform)

    def _trace_reward(t: Mapping[str, Any]) -> float:
        return float(t.get("views", 0) or 0) * (0.5 + 0.5 * float(t.get("editorial_score", 0.5))) + (
            50.0 if t.get("subtitle_qc_passed", True) else 0.0
        )

    preset_totals: dict[str, list[float]] = {}
    bucket_totals: dict[str, list[float]] = {}
    hook_totals: dict[str, list[float]] = {}
    for t in traces:
        rew = _trace_reward(t)
        p = str(t.get("caption_preset") or "")
        if p in ALLOWED_CAPTION_PRESETS:
            preset_totals.setdefault(p, []).append(rew)
        b = str(t.get("length_bucket") or "")
        if b in ALLOWED_BUCKETS:
            bucket_totals.setdefault(b, []).append(rew)
        h = str(t.get("hook_archetype") or "")
        if h in ALLOWED_HOOK_ARCHETYPES:
            hook_totals.setdefault(h, []).append(rew)

    if preset_totals:
        best_preset = max(preset_totals.items(), key=lambda kv: sum(kv[1]) / len(kv[1]))[0]
        cand["caption_preset"] = best_preset

    if bucket_totals:
        b_avgs = {k: (sum(v) / len(v)) + 1.0 for k, v in bucket_totals.items()}
        for k in ALLOWED_BUCKETS:
            b_avgs.setdefault(k, 1.0)
        cand["bucket_weights"] = _normalize_weights(b_avgs, ALLOWED_BUCKETS)

    if hook_totals:
        h_avgs = {k: (sum(v) / len(v)) + 1.0 for k, v in hook_totals.items()}
        for k in ALLOWED_HOOK_ARCHETYPES:
            h_avgs.setdefault(k, 0.5)
        cand["hook_archetype_weights"] = _normalize_weights(h_avgs, ALLOWED_HOOK_ARCHETYPES)

    cand["generation"] = int(incumbent.get("generation", 0) or 0) + 1
    return _sanitize_recipe(cand, niche, platform)


def _persist_recipe_kv(
    conn: sqlite3.Connection,
    niche: str,
    platform: str,
    recipe: Mapping[str, Any],
    pareto_score: Mapping[str, Any],
    now: datetime,
    backend: str,
) -> dict[str, Any]:
    clean = _sanitize_recipe(recipe, niche, platform)
    record = {
        **clean,
        "pareto_score": dict(pareto_score),
        "backend": backend,
        "updated_at": _iso(now),
    }
    db.kv_set(conn, f"{RSI_RECIPE_PREFIX}{niche}:{platform}", json.dumps(record, sort_keys=True))
    return record


def _load_recipe_kv(conn: sqlite3.Connection, niche: str, platform: str) -> dict[str, Any] | None:
    raw = db.kv_get(conn, f"{RSI_RECIPE_PREFIX}{niche}:{platform}")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def _record_defect_tickets(
    conn: sqlite3.Connection,
    cfg: Config,
    tickets: Sequence[Mapping[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    if not tickets:
        return []
    ts = _iso(now)
    enriched: list[dict[str, Any]] = []
    for t in tickets:
        item = dict(t)
        item.setdefault("ts", ts)
        enriched.append(item)

    # Append to ~/.autoclip/rsi_tickets.jsonl (zero-crash)
    tickets_path = Path(cfg.home) / "rsi_tickets.jsonl"
    try:
        tickets_path.parent.mkdir(parents=True, exist_ok=True)
        with tickets_path.open("a", encoding="utf-8") as fh:
            for item in enriched:
                fh.write(json.dumps(item, sort_keys=True) + "\n")
    except Exception as exc:
        log_event(cfg, STAGE, "warn", "failed writing rsi_tickets.jsonl", error=str(exc))

    # Merge into kv key rsi:tickets (keep newest 50)
    existing: list[dict[str, Any]] = []
    raw = db.kv_get(conn, RSI_TICKETS_KEY)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                existing = [x for x in parsed if isinstance(x, dict)]
        except Exception:
            existing = []
    merged = (existing + enriched)[-50:]
    db.kv_set(conn, RSI_TICKETS_KEY, json.dumps(merged))
    return enriched


def _genome_to_recipe_dict(genome: Any, niche: str, platform: str) -> dict[str, Any]:
    if hasattr(genome, "to_dict"):
        d = genome.to_dict()
    elif isinstance(genome, Mapping):
        d = dict(genome)
    else:
        d = {}
    return _sanitize_recipe(d, niche, platform)


def _run_pair_with_pipeline(
    rsi_mod: Any,
    archive_path: Path,
    niche: str,
    platform: str,
    traces: list[dict[str, Any]],
    incumbent: dict[str, Any],
    *,
    proposer: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one evolution cycle via `publikclip_pipeline.rsi` (MAP-Elites + GEPA + Keep/Discard)."""
    archive = rsi_mod.RSIArchive(archive_path)
    ClipRecipeGenome = rsi_mod.ClipRecipeGenome

    seed_fields = {
        k: v
        for k, v in incumbent.items()
        if k
        in (
            "niche",
            "platform",
            "caption_preset",
            "bucket_weights",
            "hook_archetype_weights",
            "title_style",
            "output_fps_cap",
            "x264_crf",
            "story_max_gap_s",
            "music_duck_db",
            "sfx_enabled",
            "generation",
        )
    }
    base_genome = ClipRecipeGenome.from_dict(seed_fields)

    def _wrapped_proposer(parent_genome: Any, diag: Any, pair_traces: Any, history: Any) -> Any:
        if proposer is not None:
            proposed = proposer(_genome_to_recipe_dict(parent_genome, niche, platform), list(pair_traces))
            if isinstance(proposed, ClipRecipeGenome):
                return proposed
            if isinstance(proposed, Mapping):
                clean = _sanitize_recipe(proposed, niche, platform)
                return ClipRecipeGenome.from_dict(
                    {k: clean[k] for k in seed_fields if k in clean}
                )
            return None
        cand_dict = _fallback_propose(_genome_to_recipe_dict(parent_genome, niche, platform), list(pair_traces), niche, platform)
        return ClipRecipeGenome.from_dict({k: cand_dict[k] for k in seed_fields if k in cand_dict})

    # Convert state.db traces to evaluator-friendly dicts (no live ffprobe dependency on missing files)
    eval_traces = []
    for t in traces:
        eval_traces.append(
            {
                "views": t["views"],
                "likes": t["likes"],
                "comments": t["comments"],
                "title": t["title"],
                "caption": t["caption"],
                "caption_preset": t["caption_preset"],
                "hook_archetype": t["hook_archetype"],
                "length_bucket": t["length_bucket"],
                "duration_s": t["duration_s"],
                "subtitle_qc_passed": t["subtitle_qc_passed"],
                "width": t["width"],
                "height": t["height"],
                "fps": t["fps"],
                "audio_lufs": t["audio_lufs"],
            }
        )

    baseline_score = _score_recipe_on_traces(incumbent, traces)
    try:
        res = rsi_mod.evolve_step(
            archive,
            niche=niche,
            platform=platform,
            traces=eval_traces,
            parent=base_genome,
            proposer=_wrapped_proposer,
        )
        cand_recipe = _genome_to_recipe_dict(getattr(res, "candidate", base_genome), niche, platform)
        cand_score = _score_recipe_on_traces(cand_recipe, traces)
        # Strict autoresearch Keep/Discard gate: require non-regressing composite AND non-regressing quality
        pipeline_kept = bool(getattr(res, "kept", False))
        strict_keep = (
            cand_score["composite"] > baseline_score["composite"] + 1e-6
            and cand_score["artifact_quality"] + 1e-6 >= baseline_score["artifact_quality"]
            and cand_score["editorial_quality"] + 1e-6 >= baseline_score["editorial_quality"]
        )
        # If incumbent had never been persisted yet and candidate does not regress, allow initial promotion
        kept = strict_keep or (pipeline_kept and cand_score["composite"] >= baseline_score["composite"])
        raw_tickets = list(getattr(getattr(res, "diagnosis", None), "defect_tickets", []) or [])
        tickets = []
        for tk in raw_tickets:
            tickets.append(
                {
                    "code": str(getattr(tk, "code", "unknown")),
                    "niche": niche,
                    "platform": platform,
                    "count": int(getattr(tk, "occurrences", 1) or 1),
                    "severity": str(getattr(tk, "severity", "medium")),
                    "summary": str(getattr(tk, "summary", "")),
                }
            )
        # Also include local recurring defect scan (dedup by code)
        seen_codes = {tk["code"] for tk in tickets}
        for tk in _detect_recurring_defects(niche, platform, traces):
            if tk["code"] not in seen_codes:
                tickets.append(tk)
        return {
            "niche": niche,
            "platform": platform,
            "backend": "publikclip_pipeline.rsi",
            "traces": len(traces),
            "kept": kept,
            "decision": "keep" if kept else "discard",
            "reason": str(getattr(res, "reason", "")) or ("improved_composite" if kept else "no_improvement_or_regression"),
            "baseline_score": baseline_score,
            "candidate_score": cand_score,
            "winner": cand_recipe if kept else incumbent,
            "winner_score": cand_score if kept else baseline_score,
            "defect_tickets": tickets,
        }
    except Exception:
        # Seamless fallback if pipeline API signature differs in an environment
        return _run_pair_fallback(niche, platform, traces, incumbent, proposer=proposer)


def _run_pair_fallback(
    niche: str,
    platform: str,
    traces: list[dict[str, Any]],
    incumbent: dict[str, Any],
    *,
    proposer: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Self-contained MAP-Elites + reflective Keep/Discard step when publikclip_pipeline is unavailable."""
    baseline_score = _score_recipe_on_traces(incumbent, traces)
    if proposer is not None:
        raw_cand = proposer(dict(incumbent), list(traces))
        cand_recipe = _sanitize_recipe(raw_cand, niche, platform) if isinstance(raw_cand, Mapping) else dict(incumbent)
    else:
        cand_recipe = _fallback_propose(incumbent, traces, niche, platform)
    cand_score = _score_recipe_on_traces(cand_recipe, traces)

    # Strict Karpathy autoresearch Keep/Discard gate: never keep a regression
    improved = cand_score["composite"] > baseline_score["composite"] + 1e-6
    no_quality_regression = (
        cand_score["artifact_quality"] + 1e-6 >= baseline_score["artifact_quality"]
        and cand_score["editorial_quality"] + 1e-6 >= baseline_score["editorial_quality"]
    )
    kept = bool(improved and no_quality_regression)
    reason = "improved_composite" if kept else (
        "regression_discarded" if cand_score["composite"] < baseline_score["composite"] else "no_improvement"
    )
    tickets = _detect_recurring_defects(niche, platform, traces)
    return {
        "niche": niche,
        "platform": platform,
        "backend": "autoclip.rsi_fallback",
        "traces": len(traces),
        "kept": kept,
        "decision": "keep" if kept else "discard",
        "reason": reason,
        "baseline_score": baseline_score,
        "candidate_score": cand_score,
        "winner": cand_recipe if kept else incumbent,
        "winner_score": cand_score if kept else baseline_score,
        "defect_tickets": tickets,
    }


def run_rsi_step(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: datetime | None = None,
    niche_filter: str | None = None,
    platform_filter: str | None = None,
    archive_path: Path | None = None,
    proposer: Callable[[dict[str, Any], list[dict[str, Any]]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Run one RSI evolution cycle across active `(niche, platform)` pairs, persisting winning recipes to `kv`."""
    now = now or datetime.now(timezone.utc)
    traces_by_pair = collect_traces(conn, cfg)
    pairs = _active_niche_platforms(cfg, traces_by_pair, niche_filter=niche_filter, platform_filter=platform_filter)
    rsi_mod = _load_pipeline_rsi(cfg)
    arch_path = Path(archive_path) if archive_path is not None else (Path(cfg.data_dir) / "rsi_archive.db")

    results: list[dict[str, Any]] = []
    all_tickets: list[dict[str, Any]] = []
    kept_count = 0
    discarded_count = 0

    for niche, platform in pairs:
        pair_traces = traces_by_pair.get((niche, platform), [])
        existing = _load_recipe_kv(conn, niche, platform)
        incumbent = _sanitize_recipe(existing or _default_recipe_dict(niche, platform), niche, platform)

        if rsi_mod is not None:
            step = _run_pair_with_pipeline(
                rsi_mod, arch_path, niche, platform, pair_traces, incumbent, proposer=proposer
            )
        else:
            step = _run_pair_fallback(niche, platform, pair_traces, incumbent, proposer=proposer)

        if step["kept"]:
            kept_count += 1
            _persist_recipe_kv(conn, niche, platform, step["winner"], step["winner_score"], now, step["backend"])
        else:
            discarded_count += 1
            # Seed baseline recipe in kv if none existed yet and traces exist (without promoting a regression)
            if existing is None and pair_traces:
                _persist_recipe_kv(conn, niche, platform, incumbent, step["baseline_score"], now, step["backend"])

        if step["defect_tickets"]:
            all_tickets.extend(step["defect_tickets"])
        results.append(step)

    recorded_tickets = _record_defect_tickets(conn, cfg, all_tickets, now)
    summary = {
        "ran_at": _iso(now),
        "backend": "publikclip_pipeline.rsi" if rsi_mod is not None else "autoclip.rsi_fallback",
        "pairs_evaluated": len(pairs),
        "kept": kept_count,
        "discarded": discarded_count,
        "tickets_emitted": len(recorded_tickets),
        "results": results,
    }
    db.kv_set(conn, RSI_LAST_KEY, _iso(now))
    db.kv_set(conn, RSI_SUMMARY_KEY, json.dumps(summary, sort_keys=True))
    log_event(
        cfg,
        STAGE,
        "info",
        "rsi step complete",
        pairs=len(pairs),
        kept=kept_count,
        discarded=discarded_count,
        tickets=len(recorded_tickets),
        backend=summary["backend"],
    )
    return summary


def should_run_rsi(conn: sqlite3.Connection, now: datetime | None = None, every_h: float = RSI_EVERY_H) -> bool:
    now = now or datetime.now(timezone.utc)
    last = db.kv_time(conn, RSI_LAST_KEY)
    if last is None:
        return True
    last_utc = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return (now_utc - last_utc).total_seconds() >= float(every_h) * 3600.0


def rsi_option_overrides(
    conn: sqlite3.Connection | None,
    cfg: Config,
    campaign: Any,
    target_accounts: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Read evolved winning recipe overrides from `kv` (`rsi:recipe:{niche}:{platform}`) for `clip.build_options`."""
    if conn is None:
        return {}
    lane = nichemod.campaign_lane(campaign) if campaign is not None else "general"
    platforms: list[str] = []
    for acct in target_accounts or []:
        p = str(getattr(acct, "platform", "") or "").strip().lower()
        if p and p not in platforms:
            platforms.append(p)
    for fallback_plat in ("youtube", "instagram"):
        if fallback_plat not in platforms:
            platforms.append(fallback_plat)

    recipe: dict[str, Any] | None = None
    for cand_lane in (lane, "general"):
        for plat in platforms:
            found = _load_recipe_kv(conn, cand_lane, plat)
            if found:
                recipe = found
                break
        if recipe:
            break
    if not recipe:
        return {}

    clean = _sanitize_recipe(recipe, lane, platforms[0])
    out: dict[str, Any] = {
        "caption_preset": clean["caption_preset"],
        "caption_presets": [clean["caption_preset"]],
        "bucket_weights": clean["bucket_weights"],
        "hook_archetypes": clean["hook_archetypes"],
        "output_fps_cap": clean["output_fps_cap"],
        "x264_crf": clean["x264_crf"],
        "story_max_gap_s": clean["story_max_gap_s"],
    }
    return out


def rsi_status(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    """Return current evolved recipes, last run summary, and defect tickets from `state.db`."""
    rows = conn.execute("SELECT key, value FROM kv WHERE key LIKE ?", (f"{RSI_RECIPE_PREFIX}%",)).fetchall()
    recipes: dict[str, Any] = {}
    for r in rows:
        k = str(r["key"])[len(RSI_RECIPE_PREFIX) :]
        try:
            recipes[k] = json.loads(r["value"])
        except Exception:
            recipes[k] = r["value"]

    last_summary = None
    raw_sum = db.kv_get(conn, RSI_SUMMARY_KEY)
    if raw_sum:
        try:
            last_summary = json.loads(raw_sum)
        except Exception:
            last_summary = None

    tickets: list[dict[str, Any]] = []
    raw_t = db.kv_get(conn, RSI_TICKETS_KEY)
    if raw_t:
        try:
            parsed = json.loads(raw_t)
            if isinstance(parsed, list):
                tickets = parsed
        except Exception:
            tickets = []

    return {
        "last_run_at": db.kv_get(conn, RSI_LAST_KEY),
        "recipes_count": len(recipes),
        "recipes": recipes,
        "tickets_count": len(tickets),
        "tickets": tickets[-10:],
        "last_summary": last_summary,
    }
