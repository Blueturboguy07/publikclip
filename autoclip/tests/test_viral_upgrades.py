"""Tests for viral source discovery, dual-track evergreen ranking, viral_seeds.json priority queue,
hard post-render subtitle QC gate, robotic third-person caption cleanup, accurate topic hashtags,
and duration-aware posting selection.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import clip, config, db, fetch, loop, niche as nichemod
from autoclip.post import captions as post_captions
from autoclip.post.lines import is_third_person_summary, rewrite_third_person_summary
from autoclip.research import discover, rank
from autoclip.research.allowed import resolve_allowed, validate_seed_url
from autoclip.research.models import VideoMeta
from autoclip.config import Account
from autoclip.types import Campaign, ClipRecord, Source
from researchkit import NOW, renv_factory  # noqa: F401


# ---------------------------------------------------------------------------
# 1. Popular + Featured Playlist Channel Discovery & Viral Shorts Query Fix
# ---------------------------------------------------------------------------
class _PopularPlaylistExtractor:
    """Fake extractor supporting /videos, /videos?view=0&sort=p, /playlists, playlist URLs, detail, and search."""

    def __init__(self, *, now: datetime = NOW) -> None:
        self.now = now
        self.flat_calls: list[tuple[str, int]] = []
        self.search_calls: list[tuple[str, int]] = []
        self.detail_calls: list[str] = []

        def _vid(vid: str, title: str, views: int, age_d: float, duration_s: int = 1500,
                 likes: int | None = None, heatmap: list[dict[str, float]] | None = None,
                 channel_id: str = "UC_PEBBLO", channel: str = "Pebblo", handle: str = "pebblo",
                 followers: int = 24_000_000) -> dict[str, Any]:
            ts = int((now - timedelta(days=age_d)).timestamp())
            return {
                "id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "webpage_url": f"https://www.youtube.com/watch?v={vid}",
                "title": title,
                "view_count": views,
                "like_count": likes,
                "duration": duration_s,
                "timestamp": ts,
                "channel_id": channel_id,
                "channel": channel,
                "uploader_id": f"@{handle}",
                "channel_follower_count": followers,
                "availability": "public",
                "language": "en",
                "age_limit": 0,
                "heatmap": heatmap or [],
            }

        self.videos: dict[str, dict[str, Any]] = {
            # Recent 2026 uploads (baseline ~6,250 vph = 300K in 48h)
            "rec_1111111": _vid("rec_1111111", "Daily Minecraft Mod Episode 1", 300_000, 2.0, likes=9_000),
            "rec_2222222": _vid("rec_2222222", "Daily Minecraft Mod Episode 2", 310_000, 5.0, likes=9_000),
            "rec_3333333": _vid("rec_3333333", "Daily Minecraft Mod Episode 3", 280_000, 10.0, likes=8_000),
            "rec_4444444": _vid("rec_4444444", "Daily Minecraft Mod Episode 4", 290_000, 15.0, likes=8_500),
            "rec_5555555": _vid("rec_5555555", "Daily Minecraft Mod Episode 5", 320_000, 20.0, likes=9_500),
            "rec_6666666": _vid("rec_6666666", "Daily Minecraft Mod Episode 6", 305_000, 25.0, likes=9_000),
            # Most Popular iconic classic (59M views, 5 years old, heatmap peaks + high likes)
            "pop_skinny1": _vid(
                "pop_skinny1",
                "Skinny Imposter in Among Us",
                59_000_000,
                1825.0,
                duration_s=1200,
                likes=3_800_000,
                heatmap=[
                    {"start_time": 120.0, "end_time": 140.0, "value": 0.95},
                    {"start_time": 420.0, "end_time": 450.0, "value": 0.85},
                    {"start_time": 800.0, "end_time": 820.0, "value": 0.2},
                ],
            ),
            # Featured playlist reunion hit (4.8M views, 90 days old)
            "pl_skyfac7": _vid(
                "pl_skyfac7",
                "SkyFactory 7 Reunion With Crainer",
                4_800_000,
                90.0,
                duration_s=1800,
                likes=288_000,
                heatmap=[
                    {"start_time": 300.0, "end_time": 330.0, "value": 0.90},
                ],
            ),
            # Big fan-clipper viral Short (350K subs, 1.4M views — previously discarded by <10k ceiling!)
            "ref_fanclip": _vid(
                "ref_fanclip",
                "Pebblo Skinny Imposter Funniest Moment #shorts",
                1_400_000,
                8.0,
                duration_s=35,
                likes=95_000,
                channel_id="UC_BEST_OF_PEBBLO",
                channel="Best Of Pebblo",
                handle="bestofpebblo",
                followers=350_000,
            ),
        }

    def flat(self, url: str, limit: int = 30) -> list[dict[str, Any]]:
        self.flat_calls.append((url, limit))
        if "view=0&sort=p" in url:
            return [dict(self.videos["pop_skinny1"])][:limit]
        if url.rstrip("/").endswith("/playlists"):
            return [{"id": "PL_SKYFACTORY", "_type": "playlist",
                     "url": "https://www.youtube.com/playlist?list=PL_SKYFACTORY", "title": "SkyFactory"}][:limit]
        if "list=PL_SKYFACTORY" in url:
            return [dict(self.videos["pl_skyfac7"])][:limit]
        if url.rstrip("/").endswith("/streams"):
            return []
        return [dict(self.videos[k]) for k in (
            "rec_1111111", "rec_2222222", "rec_3333333", "rec_4444444", "rec_5555555", "rec_6666666",
        )][:limit]

    def detail(self, url: str) -> dict[str, Any]:
        self.detail_calls.append(url)
        for vid, info in self.videos.items():
            if vid in url:
                return dict(info)
        raise RuntimeError(f"unknown video {url}")

    def search(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        self.search_calls.append((query, limit))
        if "pebblo" in query.lower() or "skinny imposter" in query.lower():
            return [dict(self.videos["ref_fanclip"])][:limit]
        return []


def test_popular_and_playlist_discovery_and_uncapped_viral_shorts_benchmarks(renv_factory):
    env = renv_factory(research={"per_campaign_requests": 200, "max_requests_per_run": 200})
    fx = _PopularPlaylistExtractor(now=NOW)
    env.add_campaign("camp-pebblo", urls=["https://www.youtube.com/@Pebblo"])

    env.run(fx)

    flat_urls = [u for u, _ in fx.flat_calls]
    assert any("videos?view=0&sort=p" in u for u in flat_urls), "must scan Most Popular (/videos?view=0&sort=p)"
    assert any(u.rstrip("/").endswith("/playlists") for u in flat_urls), "must scan featured /playlists"
    assert any("list=PL_SKYFACTORY" in u for u in flat_urls), "must scan videos inside discovered featured playlists"

    # Popular tab limit defaults to 25 and playlists tab limit defaults to 10
    pop_limits = [lim for u, lim in fx.flat_calls if "view=0&sort=p" in u]
    pl_limits = [lim for u, lim in fx.flat_calls if u.rstrip("/").endswith("/playlists")]
    assert pop_limits == [25]
    assert pl_limits == [10]

    # Both the 59M iconic classic and 4.8M SkyFactory 7 reunion are discovered and beat 300K daily upload
    sources = env.suggestions("camp-pebblo", kind="source")
    pop_url = "https://www.youtube.com/watch?v=pop_skinny1"
    pl_url = "https://www.youtube.com/watch?v=pl_skyfac7"
    rec_url = "https://www.youtube.com/watch?v=rec_1111111"
    assert pop_url in sources, "59M iconic classic must be discovered from Most Popular"
    assert pl_url in sources, "4.8M SkyFactory 7 hit must be discovered from featured playlists"
    assert sources[pop_url].score > sources[pl_url].score
    if rec_url in sources:
        assert sources[pl_url].score > sources[rec_url].score
    # Heatmap peaks & viral Shorts match bonus fed into ranking
    assert sources[pop_url].metrics["heatmap_peaks"] == 2
    assert sources[pop_url].metrics["score_parts"]["heatmap_peak_bonus"] > 0
    assert sources[pop_url].metrics["viral_shorts_matches"] >= 1
    assert sources[pop_url].metrics["score_parts"]["viral_shorts_match_bonus"] > 0

    # Video-title Shorts queries were NOT sliced away!
    search_qs = [q for q, _ in fx.search_calls]
    assert any('"skinny imposter in among us" shorts' == q for q in search_qs)
    assert any('"skyfactory 7 reunion with crainer" shorts' == q for q in search_qs)

    # Big fan-clipper channel (350K subs, 1.4M views) is ACCEPTED as a viral Shorts benchmark!
    refs = env.suggestions("camp-pebblo", kind="reference")
    ref_url = "https://www.youtube.com/watch?v=ref_fanclip"
    assert ref_url in refs, "large fan-clipper channels (100K-2M+ views) must NOT be discarded by <10k ceiling"
    assert refs[ref_url].score > 50.0


def test_ref_queries_never_slices_away_video_title_queries_even_at_small_limit():
    class _DummyCtx:
        p = {"ref_queries": 3}

    c1 = discover.Candidate(
        meta=VideoMeta(id="v1", url="https://www.youtube.com/watch?v=v1", title="Skinny Imposter in Among Us"),
        parts=rank.ScoreParts(score=50.0), entry=None, recent_hours=None, recent_vph_v=None, moments=[], stale_h=None, age_h=48.0,  # type: ignore[arg-type]
    )
    qs = discover.ref_queries(_DummyCtx(), "Pebblo", [c1])  # type: ignore[arg-type]
    assert len(qs) == 3
    assert any('"skinny imposter in among us" shorts' == q for q in qs), "title Shorts query must not be sliced off"


# ---------------------------------------------------------------------------
# 2. Dual-Track Evergreen + Velocity Ranking
# ---------------------------------------------------------------------------
def test_dual_track_evergreen_and_velocity_ranking():
    # Channel baseline: 300K in 48h = 6,250 vph
    baseline = 6250.0

    # 59M-view 5-year-old iconic classic
    classic_59m = rank.source_score(
        views=59_000_000, age_h=1825 * 24.0, baseline=baseline, baseline_n=10, duration_s=1200,
        like_count=3_540_000, heatmap_peaks=3, heatmap_max_intensity=0.95,
        viral_shorts_matches=2, viral_shorts_max_views=1_500_000,
    )
    # 4.8M-view 90-day-old SkyFactory 7 reunion
    reunion_4_8m = rank.source_score(
        views=4_800_000, age_h=90 * 24.0, baseline=baseline, baseline_n=10, duration_s=1800,
        like_count=264_000, heatmap_peaks=2, heatmap_max_intensity=0.88,
    )
    # Random 300K daily upload (48h old, ratio=1.0 -> passes via evergreen 300K, low score)
    daily_300k = rank.source_score(
        views=300_000, age_h=48.0, baseline=baseline, baseline_n=10, duration_s=1200,
        like_count=9_000,
    )
    # Stale 200-view upload -> rejected
    stale_200 = rank.source_score(
        views=200, age_h=480.0, baseline=baseline, baseline_n=10, duration_s=1200,
    )

    assert classic_59m is not None and reunion_4_8m is not None and daily_300k is not None
    assert stale_200 is None
    assert classic_59m.evergreen_iconic_score > 40.0
    assert reunion_4_8m.evergreen_iconic_score > 35.0
    assert classic_59m.score > reunion_4_8m.score > daily_300k.score

    # Verify each individual engagement bonus strictly increases score
    base = rank.source_score(views=1_000_000, age_h=90 * 24.0, baseline=baseline, baseline_n=10, duration_s=1200)
    with_likes = rank.source_score(views=1_000_000, age_h=90 * 24.0, baseline=baseline, baseline_n=10, duration_s=1200, like_count=80_000)
    with_heat = rank.source_score(views=1_000_000, age_h=90 * 24.0, baseline=baseline, baseline_n=10, duration_s=1200, heatmap_peaks=2, heatmap_max_intensity=0.9)
    with_shorts = rank.source_score(views=1_000_000, age_h=90 * 24.0, baseline=baseline, baseline_n=10, duration_s=1200, viral_shorts_matches=2, viral_shorts_max_views=500_000)
    assert base is not None and with_likes is not None and with_heat is not None and with_shorts is not None
    assert with_likes.score > base.score and with_likes.like_ratio_bonus > 0
    assert with_heat.score > base.score and with_heat.heatmap_peak_bonus > 0
    assert with_shorts.score > base.score and with_shorts.viral_shorts_match_bonus > 0


# ---------------------------------------------------------------------------
# 3. Priority Viral Seed URLs (viral_seeds.json) + allowed.py Compliance
# ---------------------------------------------------------------------------
def test_viral_seeds_priority_queue_and_compliance_validation(tmp_path: Path):
    cfg = config.Config(home=tmp_path / "home", data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    camp = Campaign(
        id="camp-pebblo",
        source="contentrewards",
        url="https://contentrewards.com/c/pebblo",
        title="Pebblo Gaming Clipping",
        kind="clipping",
        brief_text="Clip Pebblo YouTube videos.",
        source_footage_urls=["https://www.youtube.com/@Pebblo"],
        platforms=["instagram", "youtube"],
        status="joined",
    )
    db.upsert_campaign(conn, camp)

    good_seed = "https://www.youtube.com/watch?v=pop_skinny1"
    bad_channel_seed = "https://www.youtube.com/watch?v=pirate_9999"
    bad_domain_seed = "https://vimeo.com/123456789"
    (cfg.data_dir / "viral_seeds.json").write_text(
        json.dumps({
            "camp-pebblo": [good_seed, bad_channel_seed, bad_domain_seed],
            "deprioritized_campaigns": ["camp-low"],
            "campaign_priority_overrides": {"camp-pebblo": 100.0},
        }),
        encoding="utf-8",
    )

    loaded = config.load_viral_seeds(cfg)
    assert loaded.urls_for("camp-pebblo") == [good_seed, bad_channel_seed, bad_domain_seed]
    assert "camp-low" in loaded.deprioritized_campaigns
    assert loaded.campaign_priority_overrides["camp-pebblo"] == 100.0

    def _fake_detail(u: str) -> dict[str, Any]:
        if "pop_skinny1" in u:
            return {"id": "pop_skinny1", "webpage_url": good_seed, "channel_id": "UC_SS", "uploader_id": "@Pebblo", "channel": "Pebblo"}
        return {"id": "pirate_9999", "webpage_url": bad_channel_seed, "channel_id": "UC_PIRATE", "uploader_id": "@PirateReuploads", "channel": "Pirate"}

    ok_good, reason_good = validate_seed_url(camp, good_seed, cfg=cfg, detail_fn=_fake_detail)
    ok_bad_ch, reason_bad_ch = validate_seed_url(camp, bad_channel_seed, cfg=cfg, detail_fn=_fake_detail)
    ok_bad_dom, reason_bad_dom = validate_seed_url(camp, bad_domain_seed, cfg=cfg, detail_fn=_fake_detail)
    assert ok_good and reason_good == "verified_channel_match"
    assert not ok_bad_ch and reason_bad_ch == "outside_allowed"
    assert not ok_bad_dom and reason_bad_dom in ("outside_allowed", "opaque_url")

    # fetch.run places compliant seed URL FIRST and never downloads rejected seeds
    called_urls: list[str] = []

    def _fake_dl(url: str, dest_dir: Path) -> list[Path]:
        called_urls.append(url)
        out = dest_dir / f"vid_{len(called_urls)}.mp4"
        out.write_bytes(b"fake-mp4-data-" + url.encode("utf-8"))
        return [out]

    fetch.run(conn, cfg, "camp-pebblo", downloader=_fake_dl, seed_detail_fn=_fake_detail)
    assert called_urls[0] == good_seed, "compliant viral seed must be placed at the front of the fetch queue"
    assert bad_channel_seed not in called_urls
    assert bad_domain_seed not in called_urls

    # work_order honors campaign_priority_overrides & deprioritized_campaigns
    acct = Account(id="ig1", platform="instagram", profile_dir=cfg.profiles_dir / "ig1", niche="gaming", active=True)
    cfg.accounts = [acct]
    camp_mid = Campaign(
        id="camp-mid", source="contentrewards", url="https://contentrewards.com/c/mid",
        title="Mid Gaming", kind="clipping", source_footage_urls=["https://www.youtube.com/@Mid"],
        platforms=["instagram"], status="joined", score=50.0,
    )
    camp_low = Campaign(
        id="camp-low", source="contentrewards", url="https://contentrewards.com/c/low",
        title="Deprioritized Gaming", kind="clipping", source_footage_urls=["https://www.youtube.com/@Low"],
        platforms=["instagram"], status="joined", score=99.0,
    )
    camp.score = 10.0
    db.upsert_campaign(conn, camp)
    db.upsert_campaign(conn, camp_mid)
    db.upsert_campaign(conn, camp_low)

    wo = loop.work_order(conn, cfg, now=NOW)
    ids = [c.id for _lane, _rank, c in wo]
    assert ids.index("camp-pebblo") < ids.index("camp-mid") < ids.index("camp-low")


# ---------------------------------------------------------------------------
# 4. Hard Post-Render Subtitle QC Gate in clip.py
# ---------------------------------------------------------------------------
def test_hard_post_render_subtitle_qc_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.Config(home=tmp_path / "home", data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    camp = Campaign(
        id="camp-qc", source="contentrewards", url="https://contentrewards.com/c/qc",
        title="Founder Podcast Clipping", kind="clipping",
        brief_text="Clip podcast insights.", platforms=["instagram"], status="joined",
    )
    db.upsert_campaign(conn, camp)
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"src")
    src = Source(campaign_id=camp.id, path=str(src_mp4), sha256="a" * 64)
    

    job_dir = tmp_path / "jobs" / "job1"
    job_dir.mkdir(parents=True)

    def _mk(name: str) -> str:
        p = job_dir / name
        p.write_bytes(b"rendered-" + name.encode("utf-8"))
        return str(p)

    render_payload = {
        "captions_burned": True,
        "outputs": [
            # 1. Spoken clip with captions_burned=False -> MUST be excluded
            {"clip": 0, "path": _mk("c0.mp4"), "segments": [{"start": 0.0, "end": 28.0}], "duration": 28.0, "score": 9.0,
             "captions_burned": False, "cap_dialogue_count": 12, "qc": {"passed": True}},
            # 2. Spoken clip with cap_dialogue_count=0 -> MUST be excluded
            {"clip": 1, "path": _mk("c1.mp4"), "segments": [{"start": 30.0, "end": 58.0}], "duration": 30.0, "score": 8.8,
             "captions_burned": True, "cap_dialogue_count": 0, "qc": {"passed": True}},
            # 3. Spoken clip with qc.passed=False -> MUST be excluded
            {"clip": 2, "path": _mk("c2.mp4"), "segments": [{"start": 60.0, "end": 88.0}], "duration": 32.0, "score": 8.7,
             "captions_burned": True, "cap_dialogue_count": 10, "qc": {"passed": False, "reasons": ["no_subtitles"]}},
            # 4. Spoken clip passing all QC -> MUST be ready
            {"clip": 3, "path": _mk("c3.mp4"), "segments": [{"start": 90.0, "end": 118.0}], "duration": 29.0, "score": 8.5,
             "captions_burned": True, "cap_dialogue_count": 14, "qc": {"passed": True}},
            # 5. Action clip exempt from spoken subtitle gate -> MUST be ready
            {"clip": 4, "path": _mk("c4.mp4"), "segments": [{"start": 120.0, "end": 148.0}], "duration": 25.0, "score": 8.2,
             "mode": "action", "captions_burned": False, "cap_dialogue_count": 0},
        ],
    }
    score_payload = {
        "clips": [
            {"clip": i, "summary": f"Sharp insight number {i}", "mode": "action" if i == 4 else "spoken"}
            for i in range(5)
        ]
    }
    (job_dir / "render.json").write_text(json.dumps(render_payload), encoding="utf-8")
    (job_dir / "score.json").write_text(json.dumps(score_payload), encoding="utf-8")
    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {}))

    ready = clip.run(conn, cfg, src, camp)
    assert len(ready) == 2, "only the passing spoken clip and exempt action clip may reach ready"

    rows = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM clips").fetchall()}
    assert list(rows.values()).count("excluded") == 3
    assert list(rows.values()).count("ready") == 2

    # Check exact exclude reasons logged via log_event
    log_text = "\n".join(p.read_text(encoding="utf-8") for p in cfg.logs_dir.glob("*.jsonl"))
    assert "qc_captions_not_burned" in log_text
    assert "qc_zero_cap_dialogues" in log_text
    assert "qc_visual_failed:no_subtitles" in log_text


def test_subtitle_qc_gate_backward_compatible_with_minimal_render_json():
    # Minimal fake render.json omitting captions_burned, cap_dialogue_count, qc -> passes
    assert clip.subtitle_qc_failure({"outputs": []}, {"clip": 0}, {}) is None
    # Top-level render.json captions_burned=False -> fails spoken clip, exempts music clip
    assert clip.subtitle_qc_failure({"captions_burned": False}, {"clip": 0}, {}) == "qc_captions_not_burned"
    assert clip.subtitle_qc_failure({"captions_burned": False}, {"clip": 0, "mode": "music"}, {}) is None
    # Pipeline render/qc.py schema writes `"ok": bool` (not `"passed"`)
    assert clip.subtitle_qc_failure({}, {"clip": 0, "qc": {"ok": False, "reason": "no_visible_subtitles"}}, {}) == "qc_visual_failed:no_visible_subtitles"
    assert clip.subtitle_qc_failure({}, {"clip": 0, "qc": {"ok": False}}, {}) == "qc_visual_failed:failed"
    assert clip.subtitle_qc_failure({}, {"clip": 0, "qc": {"ok": True}}, {}) is None


def test_viral_seeds_priority_urls_schema_and_qc_ok_false_blocks_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.Config(home=tmp_path / "home", data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    (cfg.home / "viral_seeds.json").write_text(
        json.dumps({"priority_urls": {"c1": ["https://www.youtube.com/watch?v=abc12345678"]}}),
        encoding="utf-8",
    )
    loaded = config.load_viral_seeds(cfg)
    assert loaded.seeds["c1"] == ["https://www.youtube.com/watch?v=abc12345678"]
    assert loaded.urls_for("c1") == ["https://www.youtube.com/watch?v=abc12345678"]

    conn = db.connect(cfg)
    camp = Campaign(
        id="c1", source="contentrewards", url="https://contentrewards.com/c/c1",
        title="Podcast Clipping", kind="clipping",
        brief_text="Clip podcast insights.", platforms=["instagram"], status="joined",
    )
    db.upsert_campaign(conn, camp)
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"src")
    src = Source(campaign_id=camp.id, path=str(src_mp4), sha256="b" * 64)
    job_dir = tmp_path / "jobs" / "job_ok_schema"
    job_dir.mkdir(parents=True)
    p_bad = job_dir / "bad.mp4"
    p_good = job_dir / "good.mp4"
    p_bad.write_bytes(b"bad-mp4")
    p_good.write_bytes(b"good-mp4")
    (job_dir / "render.json").write_text(json.dumps({
        "captions_burned": True,
        "outputs": [
            {"clip": 0, "path": str(p_bad), "segments": [{"start": 0.0, "end": 25.0}], "duration": 25.0, "score": 9.0,
             "captions_burned": True, "cap_dialogue_count": 8, "qc": {"ok": False}},
            {"clip": 1, "path": str(p_good), "segments": [{"start": 30.0, "end": 55.0}], "duration": 25.0, "score": 8.5,
             "captions_burned": True, "cap_dialogue_count": 8, "qc": {"ok": True}},
        ],
    }), encoding="utf-8")
    (job_dir / "score.json").write_text(json.dumps({
        "clips": [{"clip": 0, "summary": "First clip"}, {"clip": 1, "summary": "Second clip"}],
    }), encoding="utf-8")
    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {}))

    ready = clip.run(conn, cfg, src, camp)
    assert len(ready) == 1, "qc={'ok': False} must block ready while qc={'ok': True} passes"
    statuses = [r["status"] for r in conn.execute("SELECT status FROM clips ORDER BY id").fetchall()]
    assert statuses.count("excluded") == 1
    assert statuses.count("ready") == 1


# ---------------------------------------------------------------------------
# 5. Robotic Third-Person Captions, Topic Hashtags, and Duration Preference
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected_absent", [
    ("The speaker announces a massive shift in AI inference pricing", "the speaker announces"),
    ("The host warns that most founders burn cash before product-market fit", "the host warns"),
    ("One speaker asks whether AI agents will replace junior developers", "one speaker asks"),
    ("The speakers push back against the myth that you need VC money", "the speakers push back"),
])
def test_robotic_third_person_prefixes_rewritten(raw: str, expected_absent: str):
    assert is_third_person_summary(raw)
    rewritten = rewrite_third_person_summary(raw)
    assert expected_absent not in rewritten.lower()
    assert len(rewritten.split()) >= 4

    # post.captions.build_caption & youtube_title also strip robotic prefixes
    built = post_captions.build_caption(raw + "\n\n#ai", ["#ai"])
    assert expected_absent not in built.lower()
    yt = post_captions.youtube_title(raw)
    assert expected_absent not in yt.lower()


def test_clip_uses_hook_line_or_quote_when_summary_is_robotic():
    camp = Campaign(
        id="camp-higgs", source="contentrewards", url="https://contentrewards.com/c/higgs",
        title="Higgsfield 20VC Clipping", kind="clipping",
        brief_text="Clip the best AI and VC moments from Higgsfield on 20VC. No copyrighted music.",
        platforms=["instagram", "youtube"],
    )
    out = clip.caption_for_entry(
        entry={},
        clip_score={
            "summary": "The host warns that AI video startups without distribution will die",
            "hook_line": "Distribution beats model quality every single time",
        },
        campaign=camp,
        platform="instagram",
        niche="music and podcasts",
    )
    assert "the host warns" not in out["caption"].lower()
    assert "Distribution beats model quality every single time" in out["caption"]
    tags_lower = {t.lower() for t in out["hashtags"]}
    assert tags_lower & {"#music", "#livemusic", "#newmusic", "#musicclips"} == set()
    assert "#ai" in tags_lower
    assert "#vc" in tags_lower or "#startups" in tags_lower


def test_mo_gawdat_and_20vc_never_get_music_hashtags():
    mo_camp = Campaign(
        id="camp-mo", source="contentrewards", url="https://contentrewards.com/c/mo",
        title="Mo Gawdat AI & Happiness Clipping", kind="clipping",
        brief_text="Share Mo Gawdat's sharpest thoughts on AI, happiness, and mindset. Avoid background music.",
        platforms=["instagram", "youtube"],
    )
    assert nichemod.is_spoken_campaign(mo_camp)
    for plat in ("instagram", "youtube"):
        out = clip.caption_for_entry(
            entry={},
            clip_score={"summary": "The speaker announces why AI could make humans happier if we act now"},
            campaign=mo_camp,
            platform=plat,
            niche="music and live",
        )
        tags_lower = {t.lower() for t in out["hashtags"]}
        assert tags_lower & {"#music", "#livemusic", "#newmusic", "#musicclips"} == set()
        assert "#ai" in tags_lower and "#mindset" in tags_lower
        assert "the speaker announces" not in out["caption"].lower()


def test_duration_preference_prioritizes_crisp_15_to_45s_over_55s_rambling(tmp_path: Path):
    assert clip.effective_clip_score(8.0, 28.0) > clip.effective_clip_score(8.5, 62.0)
    assert clip.effective_clip_score(8.0, 30.0) == clip.effective_clip_score(8.0, 42.0)

    cfg = config.Config(home=tmp_path / "home", data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    acct = Account(id="ig1", platform="instagram", profile_dir=cfg.profiles_dir / "ig1", niche="gaming", active=True)
    cfg.accounts = [acct]
    camp = Campaign(
        id="camp-dur", source="contentrewards", url="https://contentrewards.com/c/dur",
        title="Pebblo Gaming", kind="clipping", platforms=["instagram"], status="joined",
    )
    db.upsert_campaign(conn, camp)

    # Seed 5 past posts so pick_clip is in normal score-ranking mode (past FIRST_POSTS_BY_ORIGINALITY)
    for i in range(5):
        conn.execute(
            "INSERT INTO posts(id, clip_id, account_id, platform, status, posted_at) VALUES (?,?,?,?,?,?)",
            (i + 1, f"old{i}", acct.id, "instagram", "published", NOW.isoformat()),
        )
    conn.commit()

    f_long = cfg.clips_dir / "long.mp4"
    f_crisp = cfg.clips_dir / "crisp.mp4"
    f_long.write_bytes(b"long")
    f_crisp.write_bytes(b"crisp")

    c_long = ClipRecord(
        id="clip-long", campaign_id=camp.id, source_sha256="1" * 64, path=str(f_long),
        duration_s=62.0, score=8.5, best_platform="instagram", originality=["hook_overlay"],
        caption_text="Long rambling moment", hashtags=["#gaming", "#gamer", "#gameplay"], title="Long rambling moment",
    )
    c_crisp = ClipRecord(
        id="clip-crisp", campaign_id=camp.id, source_sha256="2" * 64, path=str(f_crisp),
        duration_s=28.0, score=8.0, best_platform="instagram", originality=["hook_overlay"],
        caption_text="Crisp viral clutch moment", hashtags=["#gaming", "#gamer", "#gameplay"], title="Crisp viral clutch moment",
    )
    db.save_clip(conn, c_long, status="ready")
    db.save_clip(conn, c_crisp, status="ready")

    picked = loop.pick_clip(conn, acct, NOW)
    assert picked is not None
    assert picked[0].id == "clip-crisp", "crisp 28s clip (8.0) must beat sluggish 62s clip (8.5)"


def test_only_campaigns_yaml_parsing_and_prefix_matching(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "accounts.yaml").write_text(
        """accounts:
  - id: yt_pebblo
    platform: youtube
    niche: gaming
    active: true
    only_campaigns:
      - " 210d2118-75aa-42e9-ac43-a5610d2f4dd4 "
      - ""
  - id: yt_pebblo_prefix
    platform: youtube
    niche: gaming
    active: true
    only_campaigns: "  210d2118  "
  - id: yt_general_gaming
    platform: youtube
    niche: gaming
    active: true
""",
        encoding="utf-8",
    )
    cfg = config.load(home)
    pebblo_acct = cfg.account("yt_pebblo")
    prefix_acct = cfg.account("yt_pebblo_prefix")
    unpinned_acct = cfg.account("yt_general_gaming")
    assert pebblo_acct is not None and pebblo_acct.only_campaigns == ("210d2118-75aa-42e9-ac43-a5610d2f4dd4",)
    assert prefix_acct is not None and prefix_acct.only_campaigns == ("210d2118",)
    assert unpinned_acct is not None and unpinned_acct.only_campaigns == ()

    camp_pebblo = Campaign(
        id="210d2118-75aa-42e9-ac43-a5610d2f4dd4",
        source="contentrewards",
        url="https://contentrewards.com/c/pebblo",
        title="Pebblo Gaming Clips",
        kind="clipping",
        platforms=["youtube"],
        status="joined",
    )
    camp_g2g = Campaign(
        id="bb11120c-1111-4222-8333-444444444444",
        source="contentrewards",
        url="https://contentrewards.com/c/g2g",
        title="G2G Gaming Clips",
        kind="clipping",
        platforms=["youtube"],
        status="joined",
    )
    camp_tyr = Campaign(
        id="206c3009-1111-4222-8333-444444444444",
        source="contentrewards",
        url="https://contentrewards.com/c/tyr",
        title="Tyr Gaming Clips",
        kind="clipping",
        platforms=["youtube"],
        status="joined",
    )

    # Exact ID pinning
    assert nichemod.account_allows_campaign(pebblo_acct, camp_pebblo.id) is True
    assert nichemod.account_allows_campaign(pebblo_acct, camp_g2g.id) is False
    assert nichemod.account_allows_campaign(pebblo_acct, camp_tyr.id) is False

    # Prefix pinning
    assert nichemod.account_allows_campaign(prefix_acct, camp_pebblo.id) is True
    assert nichemod.account_allows_campaign(prefix_acct, camp_g2g.id) is False
    assert nichemod.account_allows_campaign(prefix_acct, camp_tyr.id) is False

    # Unpinned account remains 100% backward compatible
    assert nichemod.account_allows_campaign(unpinned_acct, camp_pebblo.id) is True
    assert nichemod.account_allows_campaign(unpinned_acct, camp_g2g.id) is True
    assert nichemod.account_allows_campaign(unpinned_acct, camp_tyr.id) is True

    # lane_accounts enforcement
    accounts = [pebblo_acct, prefix_acct, unpinned_acct]
    assert [a.id for a in nichemod.lane_accounts(accounts, camp_pebblo)] == [
        "yt_pebblo", "yt_pebblo_prefix", "yt_general_gaming",
    ]
    assert [a.id for a in nichemod.lane_accounts(accounts, camp_g2g)] == ["yt_general_gaming"]
    assert [a.id for a in nichemod.lane_accounts(accounts, camp_tyr)] == ["yt_general_gaming"]


def test_only_campaigns_enforced_in_scan_clips_pick_clip_and_account_niche(tmp_path: Path):
    cfg = config.Config(home=tmp_path / "home", data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    pebblo_id = "210d2118-75aa-42e9-ac43-a5610d2f4dd4"
    g2g_id = "bb11120c-1111-4222-8333-444444444444"
    tyr_id = "206c3009-1111-4222-8333-444444444444"

    yt_pebblo = Account(
        id="yt_pebblo",
        platform="youtube",
        profile_dir=cfg.profiles_dir / "yt_pebblo",
        niche="gaming",
        active=True,
        only_campaigns=(pebblo_id,),
    )
    yt_prefix = Account(
        id="yt_pebblo_prefix",
        platform="youtube",
        profile_dir=cfg.profiles_dir / "yt_pebblo_prefix",
        niche="gaming",
        active=True,
        only_campaigns=("210d2118",),
    )
    yt_any = Account(
        id="yt_any_gaming",
        platform="youtube",
        profile_dir=cfg.profiles_dir / "yt_any_gaming",
        niche="gaming",
        active=True,
    )
    cfg.accounts = [yt_pebblo, yt_prefix, yt_any]

    camp_pebblo = Campaign(
        id=pebblo_id, source="contentrewards", url="https://contentrewards.com/c/pebblo",
        title="Pebblo Gaming", kind="clipping", platforms=["youtube"], status="joined",
    )
    camp_g2g = Campaign(
        id=g2g_id, source="contentrewards", url="https://contentrewards.com/c/g2g",
        title="G2G Gaming", kind="clipping", platforms=["youtube"], status="joined",
    )
    camp_tyr = Campaign(
        id=tyr_id, source="contentrewards", url="https://contentrewards.com/c/tyr",
        title="Tyr Gaming", kind="clipping", platforms=["youtube"], status="joined",
    )
    for c in (camp_pebblo, camp_g2g, camp_tyr):
        db.upsert_campaign(conn, c)

    def _add_clip(cid: str, camp_id: str, score: float, sha_ch: str) -> None:
        fpath = cfg.clips_dir / f"{cid}.mp4"
        fpath.write_bytes(cid.encode())
        db.save_clip(
            conn,
            ClipRecord(
                id=cid,
                campaign_id=camp_id,
                source_sha256=sha_ch * 64,
                path=str(fpath),
                duration_s=28.0,
                score=score,
                best_platform="youtube",
                originality=["hook_overlay"],
                caption_text=f"Clutch moment {cid}",
                hashtags=["#gaming", "#gamer", "#gameplay"],
                title=f"Clutch moment {cid}",
            ),
            status="ready",
        )

    # Higher-scoring clips exist for G2G and Tyr, lower-scoring for Pebblo
    _add_clip("clip-g2g", g2g_id, 9.8, "a")
    _add_clip("clip-tyr", tyr_id, 9.6, "b")
    _add_clip("clip-pebblo", pebblo_id, 7.5, "c")

    # Pinned exact-ID account only sees Pebblo clip
    cands, stats = loop.scan_clips(conn, yt_pebblo, NOW, mark=False)
    assert [c.id for _, c, _ in cands] == ["clip-pebblo"]
    assert stats["other_niche"] == 2
    picked = loop.pick_clip(conn, yt_pebblo, NOW, mark=False)
    assert picked is not None and picked[0].id == "clip-pebblo" and picked[1].id == pebblo_id

    # Pinned prefix account also only sees Pebblo clip
    cands_p, stats_p = loop.scan_clips(conn, yt_prefix, NOW, mark=False)
    assert [c.id for _, c, _ in cands_p] == ["clip-pebblo"]
    assert stats_p["other_niche"] == 2

    # Unpinned account sees all 3 gaming clips and picks the highest-scoring (G2G)
    cands_any, _ = loop.scan_clips(conn, yt_any, NOW, mark=False)
    assert {c.id for _, c, _ in cands_any} == {"clip-g2g", "clip-tyr", "clip-pebblo"}
    picked_any = loop.pick_clip(conn, yt_any, NOW, mark=False)
    assert picked_any is not None and picked_any[0].id == "clip-g2g"

    # When only G2G/Tyr clips exist, yt_pebblo gets nothing
    conn.execute("UPDATE clips SET status='posted' WHERE id='clip-pebblo'")
    conn.commit()
    assert loop.pick_clip(conn, yt_pebblo, NOW, mark=False) is None
    assert loop.pick_clip(conn, yt_prefix, NOW, mark=False) is None

    # _account_niche ignores pinned account for unallowed campaign
    cfg_only_pinned = config.Config(home=tmp_path / "home2", data_dir=tmp_path / "data2")
    cfg_only_pinned.accounts = [
        Account(
            id="yt_pebblo",
            platform="youtube",
            profile_dir=cfg.profiles_dir / "yt_pebblo",
            niche="music and podcasts",
            active=True,
            only_campaigns=(pebblo_id,),
        )
    ]
    assert clip._account_niche(cfg_only_pinned, camp_g2g) == "gaming"
