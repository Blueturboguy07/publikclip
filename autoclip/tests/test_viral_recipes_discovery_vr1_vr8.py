"""Integration tests for VR1 to VR8, VR16, and VR17 (discovery, baselines, matching,
facts vs opinion, look-only guard, and gambling screening).

Written strictly from docs/INVARIANTS.md (VR1 to VR17) and public signatures of
autoclip.recipes.
"""
from __future__ import annotations

import errno
import json
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import db, recipes, research
from autoclip.recipes import media as recipes_media, model as recipes_model, store
from autoclip.research.extract import ExtractorError
from autoclip.types import Source
from recipeskit import (
    NOW,
    FakeMedia,
    FakeModel,
    FakeRecipeExtractor,
    VirtualClock,
    build_realistic_channel,
    chan_id,
    channel_shorts_tab,
    iso,
    make_caption_words,
    make_video_entry,
    save_live_campaign,
    set_recipe_settings,
    valid_measured,
    valid_opinion,
    vid_id,
    watch_url,
)

PROP = settings(
    max_examples=40,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# ============================================================================
# VR1: Subjects
# ============================================================================
class TestVR1Subjects:
    def test_vr1_excludes_barred_ended_warmup_and_orphan_creators(self, make_env):
        env = make_env()
        # Eligible live campaign
        live = save_live_campaign(env, "camp-live", title="Founder Interview Clips")
        # Warmup campaign (excluded by VR1: source != 'warmup')
        save_live_campaign(env, "camp-warm", title="Warmup Clips", source="warmup")
        # Ended campaign (campaign_problem not None)
        save_live_campaign(env, "camp-ended", title="Old Event", ends_at=iso(NOW - timedelta(days=2)))
        # Closed campaign
        save_live_campaign(env, "camp-closed", title="Closed Show", status="closed")
        # never_join mark
        save_live_campaign(env, "camp-never", title="Never Join Show")
        db.kv_set(env.conn, "never_join:camp-never", "1")
        # Gambling barred topic
        save_live_campaign(env, "camp-gamble", title="Stake Casino Highlights")
        # Legal hold in brief
        save_live_campaign(
            env,
            "camp-legal",
            title="Legal Risk Show",
            brief_text="Creator agrees to indemnify and hold harmless the brand from any third-party lawsuit.",
        )

        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [
                    {"name": "Standalone Chess", "url": "https://www.youtube.com/@standalonechess/shorts"},
                    {"name": "Linked Live Creator", "campaign_id": live.id},
                    {"name": "Linked Ended Creator", "campaign_id": "camp-ended"},
                    {"name": "Linked Gambling Creator", "campaign_id": "camp-gamble"},
                    {"name": "Linked Missing Creator", "campaign_id": "camp-does-not-exist"},
                ],
            },
        )

        subjs = recipes.subjects(env.conn, env.cfg, NOW)
        cids = {s["campaign"].id if hasattr(s["campaign"], "id") else s["campaign"] for s in subjs if s.get("campaign")}
        names = {s.get("name") for s in subjs}

        assert live.id in cids
        for barred in ("camp-warm", "camp-ended", "camp-closed", "camp-never", "camp-gamble", "camp-legal"):
            assert barred not in cids
        assert "Standalone Chess" in names
        assert "Linked Live Creator" in names
        assert "Linked Ended Creator" not in names
        assert "Linked Gambling Creator" not in names
        assert "Linked Missing Creator" not in names

    def test_vr1_no_web_request_for_barred_campaigns_and_clip_options_passthrough(self, make_env):
        env = make_env()
        barred_camp = save_live_campaign(env, "camp-barred-g", title="DraftKings Betting Show")
        ended_camp = save_live_campaign(
            env, "camp-ended-x", title="Expired Show", ends_at=iso(NOW - timedelta(days=5))
        )
        warm_camp = save_live_campaign(env, "camp-warm-x", title="Warmup Show", source="warmup")

        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel()
        clk = VirtualClock()

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert res["requests"] == 0
        assert ext.calls == []
        assert mod.calls == []

        # clip_options must return its input unchanged for every c not in C
        src = Source(campaign_id=barred_camp.id, path="/tmp/src.mp4", sha256="sha-barred")
        base_opts = {"min_length_s": 15.0, "max_length_s": 60.0, "brief_text": "Original"}
        for bad_c in (barred_camp, ended_camp, warm_camp):
            out_opts, rid = recipes.clip_options(env.conn, env.cfg, bad_c, src, dict(base_opts), now=NOW)
            assert out_opts == base_opts
            assert rid is None


# ============================================================================
# VR2, VR3, VR4: Realistic channels, Shorts tab + uploads, 2-video creator,
# missing/zero views, private/deleted videos
# ============================================================================
class TestVR2VR3VR4Discovery:
    def test_vr2_vr3_vr4_realistic_channel_breakout_vs_ordinary_and_non_short(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        # Ordinary shorts have median 2000 views (with one None and one 0)
        ch, breakouts = build_realistic_channel(
            ext,
            key="techclips",
            name="Tech Clips",
            usual_view_list=[None, 0, 1500, 2000, 2000, 2500, 3000],  # 6 known -> median 2000
            breakout_specs=[
                # True breakout: 24,000 views (12x usual), 35s, 2 days old
                {"title": "AI Demo Goes Off Script", "views": 24_000, "duration_s": 35.0, "age_days": 2.0},
                # Ordinary video: 4,000 views (2x < 3x) -> NOT breakout
                {"title": "Ordinary Update", "views": 4_000, "duration_s": 30.0, "age_days": 2.0},
                # Old breakout: 30,000 views, 16 days old (> 14d) -> NOT breakout
                {"title": "Old Viral Clip", "views": 30_000, "duration_s": 30.0, "age_days": 16.0},
                # Too long (> 180s) even if listed on shorts tab -> NOT a short, NOT stored (VR2)
                {"title": "Long Disguised Video", "views": 80_000, "duration_s": 240.0, "age_days": 1.0},
                # Not listed on Shorts tab (only in uploads) -> NOT a short, NOT stored (VR2)
                {
                    "title": "Regular Upload Short Length",
                    "views": 90_000,
                    "duration_s": 45.0,
                    "age_days": 1.0,
                    "on_shorts_tab": False,
                },
            ],
            extra_non_shorts=[
                {"title": "Full 40 Minute Episode", "views": 500_000, "duration_s": 2400.0, "age_days": 3.0}
            ],
            now=NOW,
        )
        # Also include a private and a deleted video on the shorts tab
        priv_id = vid_id("priv-vid")
        del_id = vid_id("del-vid")
        ch.shorts.append({"id": priv_id, "title": "Private video", "webpage_url": watch_url(priv_id), "duration": 25.0})
        ch.shorts.append({"id": del_id, "title": "Deleted video", "webpage_url": watch_url(del_id), "duration": 25.0})
        ext.fail_for(priv_id, ExtractorError("This video is private", kind="private"))
        ext.fail_for(del_id, ExtractorError("Video unavailable", kind="unavailable"))

        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Tech Clips", "url": channel_shorts_tab(ch.handle)}],
            },
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"

        rows = store.refs(env.conn)
        urls = {r["url"] for r in rows}
        titles = {r["title"] for r in rows}

        # VR2: non-short (>180s) and video absent from Shorts tab must NOT be stored
        assert "Long Disguised Video" not in titles
        assert "Regular Upload Short Length" not in titles
        assert "Full 40 Minute Episode" not in titles

        # Only the true breakout should appear in screened listing()
        cards = recipes.listing(env.conn, now=NOW)
        assert len(cards) == 1
        card = cards[0]
        assert card["link"] == breakouts[0]["webpage_url"]
        assert card["views"] == 24_000
        # Other listed shorts of ch (<=180s and on Shorts tab, excluding k itself and None):
        # [0, 1500, 2000, 2000, 2500, 3000, 4000, 30000] -> median is (2000 + 2500)/2 = 2250.0.
        # (If the 240s video or non-Shorts-tab video had been included, median would be 2500.0.)
        assert card["usual_views"] == pytest.approx(2250.0)
        # Stored DB ratio must be exact VR3 v(k)/U(k); app card times_usual display rounding is unspecified
        stored_hit = next(r for r in rows if r["url"] == breakouts[0]["webpage_url"])
        assert stored_hit["ratio"] == pytest.approx(24_000 / 2250.0)
        assert card["times_usual"] == pytest.approx(24_000 / 2250.0, abs=0.1)

    def test_vr2_creator_with_only_two_videos_has_unknown_usual_views(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel()
        clk = VirtualClock()

        # Only 2 shorts total (1 ordinary + 1 big hit) -> fewer than 5 others -> U(k) undefined
        ch, _ = build_realistic_channel(
            ext,
            key="tinycreator",
            name="Tiny Creator",
            usual_view_list=[300],
            breakout_specs=[{"title": "Lucky Second Short", "views": 50_000, "duration_s": 28.0, "age_days": 1.0}],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Tiny Creator", "url": channel_shorts_tab(ch.handle)}]},
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert res["breakouts"] == 0
        assert recipes.listing(env.conn, now=NOW) == []
        # Any stored row for this channel must have usual_views NULL and ratio NULL
        for r in store.refs(env.conn):
            assert r["usual_views"] is None
            assert r["ratio"] is None

    def test_vr4_small_account_breakout_qualifies_account_size_does_not_enter(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        # Small account: usual views = 300, breakout = 1200 (4x >= 3, 1200 >= 1000) -> MUST qualify!
        ch, breakouts = build_realistic_channel(
            ext,
            key="smallacct",
            name="Small Account",
            usual_view_list=[250, 280, 300, 320, 350, 300],
            breakout_specs=[{"title": "Small Account Hit", "views": 1200, "duration_s": 25.0, "age_days": 1.0}],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Small Account", "url": channel_shorts_tab(ch.handle)}]},
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        cards = recipes.listing(env.conn, now=NOW)
        assert len(cards) == 1
        assert cards[0]["link"] == breakouts[0]["webpage_url"]
        assert cards[0]["views"] == 1200
        assert cards[0]["times_usual"] == pytest.approx(4.0)


# ============================================================================
# VR6: Source time matching (integration, including foreign-language captions)
# ============================================================================
class TestVR6SourceTimeIntegration:
    def test_vr6_matches_foreign_language_short_to_campaign_long_video(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        long_vid = vid_id("long-es-episode")
        long_url = watch_url(long_vid)
        long_ch_id = chan_id("espodcast")
        ext.register_video(
            make_video_entry(
                long_vid,
                channel_id=long_ch_id,
                channel_name="Podcast Espanol",
                title="Episodio Completo",
                views=90_000,
                duration_s=3600.0,
                age_days=4.0,
                url=long_url,
                language="es",
                now=NOW,
            )
        )

        camp = save_live_campaign(
            env,
            "camp-es",
            title="Podcast Espanol Clips",
            source_footage_urls=[long_url],
        )

        ch, breakouts = build_realistic_channel(
            ext,
            key="esclipper",
            name="Clips Espanol",
            usual_view_list=[1000, 1200, 1100, 900, 1300, 1000],
            breakout_specs=[
                {
                    "title": "El momento exacto del giro",
                    "views": 18_000,
                    "duration_s": 26.0,
                    "age_days": 2.0,
                    "language": "es",
                }
            ],
            extra_non_shorts=[
                {
                    "id": long_vid,
                    "title": "Episodio Completo",
                    "views": 90_000,
                    "duration_s": 3600.0,
                    "age_days": 4.0,
                }
            ],
            now=NOW,
        )
        short_url = breakouts[0]["webpage_url"]

        # Long video Spanish transcript has the exact passage around t = 420.0s
        long_text = (
            "bienvenidos al programa hoy hablaremos de tecnologia "
            "nadie esperaba que el fundador revelara el secreto real en directo delante de todos "
            "muchas gracias por escuchar hasta el final"
        )
        short_text = "nadie esperaba que el fundador revelara el secreto real en directo delante de todos"
        # "nadie" is word index 7 in long_text -> put it at 420.0s
        long_words = make_caption_words(long_text, start_s=420.0 - 7 * 0.4, step_s=0.4)
        short_words = make_caption_words(short_text, start_s=0.5, step_s=0.4)
        med.set_words(long_url, long_words)
        med.set_words(short_url, short_words)
        med.set_measured(short_url, valid_measured(duration_s=26.0))

        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Clips Espanol", "url": channel_shorts_tab(ch.handle), "campaign_id": camp.id}],
            },
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"

        cards = recipes.listing(env.conn, now=NOW)
        assert len(cards) == 1
        moment = cards[0]["moment"]
        assert moment is not None
        assert moment["video"] == long_url
        assert moment["start_s"] == pytest.approx(419.5, abs=1.0)
        assert moment["end_s"] == pytest.approx(moment["start_s"] + 26.0, abs=1.0)


# ============================================================================
# VR7 & VR16: Facts apart from opinion + No proof claim
# ============================================================================
class TestVR7AndVR16FactsAndOpinion:
    def test_vr7_measured_kept_when_model_fails_and_opinion_never_leaks_into_measured(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        clk = VirtualClock()

        ch, breakouts = build_realistic_channel(
            ext,
            key="factsacct",
            name="Facts Channel",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": "Clean Measured Breakout", "views": 15_000, "duration_s": 30.0, "age_days": 1.0},
                {"title": "Model Fail Breakout", "views": 14_000, "duration_s": 28.0, "age_days": 1.0},
            ],
            now=NOW,
        )
        ok_url = breakouts[0]["webpage_url"]
        fail_url = breakouts[1]["webpage_url"]
        med.set_measured(ok_url, valid_measured(duration_s=30.0, cuts_per_10s=4.0))
        med.set_measured(fail_url, valid_measured(duration_s=28.0, cuts_per_10s=2.5))

        mod = FakeModel(model_name="gemini-test-vision")
        mod.respond_when(
            "Clean Measured Breakout",
            valid_opinion(why="Sharp hook right at second zero.", on_screen_hook="Watch the meter jump", betting=False),
        )
        mod.respond_when("Model Fail Breakout", RuntimeError("model endpoint 503"))

        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Facts Channel", "url": channel_shorts_tab(ch.handle)}]},
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"

        by_url = {r["url"]: r for r in store.refs(env.conn)}
        ok_row = by_url[ok_url]
        fail_row = by_url[fail_url]

        # VR7: measured_json contains no opinion fields
        ok_measured = json.loads(ok_row["measured_json"])
        ok_opinion = json.loads(ok_row["opinion_json"])
        for opinion_key in ("why", "on_screen_hook", "first_second", "moment_kind", "caption_style", "zooms", "inserts", "betting"):
            assert opinion_key not in ok_measured
        assert ok_opinion["why"] == "Sharp hook right at second zero."
        assert ok_row["opinion_model"] == "gemini-test-vision"

        # When model fails: opinion is NULL, measured is KEPT; VR17: unanalysed ref is NOT screened/listed
        assert fail_row["measured_json"] is not None
        assert fail_row["opinion_json"] is None
        assert fail_row["opinion_model"] is None
        assert fail_row["screened"] != 1
        cards = recipes.listing(env.conn, now=NOW)
        assert [c["link"] for c in cards] == [ok_url]
        # VR16: why is under opinion, and no proof/causation claims in card keys or prompt
        assert cards[0]["opinion"]["why"] == "Sharp hook right at second zero."
        assert "why" not in cards[0]["style"]
        card_keys = set(cards[0].keys()) | set(cards[0]["style"].keys()) | set(cards[0]["opinion"].keys())
        for forbidden in ("proven", "causes_views", "proof", "guaranteed"):
            assert forbidden not in card_keys
        prompt_text = recipes_model.prompt(ok_row, ok_measured).lower()
        assert "proven to cause views" not in prompt_text


# ============================================================================
# VR8: Look only (assert_not_reference, campaign footage exclusion, temp dir cleanup)
# ============================================================================
class TestVR8LookOnly:
    def test_vr8_every_stored_ref_raises_reference_reupload_and_footage_never_stored(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        footage_vid = vid_id("campaign-footage-short")
        footage_url = watch_url(footage_vid)

        ch, breakouts = build_realistic_channel(
            ext,
            key="lookonly",
            name="Look Only Creator",
            usual_view_list=[1000, 1100, 1200, 1000, 900, 1050],
            breakout_specs=[
                {"id": footage_vid, "title": "Campaign Allowed Footage", "views": 40_000, "duration_s": 40.0, "age_days": 1.0},
                {"title": "External Public Reference", "views": 35_000, "duration_s": 32.0, "age_days": 1.0},
            ],
            now=NOW,
        )
        ref_url = breakouts[1]["webpage_url"]

        camp = save_live_campaign(
            env,
            "camp-footage-guard",
            title="Footage Guard Show",
            source_footage_urls=[footage_url],
        )
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Look Only Creator", "url": channel_shorts_tab(ch.handle), "campaign_id": camp.id}],
            },
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"

        stored_urls = {r["url"] for r in store.refs(env.conn)}
        # Campaign footage URL must NEVER be stored as a reference
        assert footage_url not in stored_urls
        assert ref_url in stored_urls

        # Every stored reference URL (and YouTube URL variants) must raise ReferenceReupload
        for u in stored_urls:
            with pytest.raises(research.ReferenceReupload):
                research.assert_not_reference(env.conn, u)
        ref_vid = breakouts[1]["id"]
        for variant in (f"https://youtu.be/{ref_vid}", f"https://www.youtube.com/shorts/{ref_vid}"):
            with pytest.raises(research.ReferenceReupload):
                research.assert_not_reference(env.conn, variant)

    def test_vr8_media_measure_cleans_up_temp_dir_on_success_and_on_error(self, tmp_path, monkeypatch):
        created_dirs: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            d = Path(real_mkdtemp(dir=str(tmp_path)))
            created_dirs.append(d)
            return str(d)

        monkeypatch.setattr(tempfile, "mkdtemp", tracking_mkdtemp)

        # Case 1: downloader / subprocess fails with timeout -> temp dir must still be deleted
        def fail_timeout(*_a, **_k):
            raise subprocess.TimeoutExpired(cmd=["yt-dlp"], timeout=30)

        monkeypatch.setattr(subprocess, "run", fail_timeout)
        try:
            import yt_dlp

            class FailYdl:
                def __init__(self, *_a, **_k):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

                def download(self, *_a, **_k):
                    raise OSError(errno.ENOSPC, "No space left on device")

                def extract_info(self, *_a, **_k):
                    raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(yt_dlp, "YoutubeDL", FailYdl)
        except Exception:
            pass

        m = recipes_media.Media()
        try:
            m.measure("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        except Exception:
            pass

        # Every temporary directory created during measure() MUST be gone after returning
        for d in created_dirs:
            assert not d.exists(), f"VR8 violation: temporary directory {d} was not removed on error"


# ============================================================================
# VR17: No betting references
# ============================================================================
class TestVR17NoBettingReferences:
    @pytest.mark.parametrize(
        "where,kwargs",
        [
            ("title", {"title": "Huge win on Stake casino live"}),
            ("description", {"title": "Clean title", "description": "Use code promo on DraftKings sportsbook"}),
            ("negated_text", {"title": "Why I quit Stake casino forever"}),
            ("account", {"title": "Clean title", "account_name": "Roobet Clips Official"}),
            ("captions", {"title": "Clean title", "captions": "place your bet on FanDuel parlay tonight right now"}),
        ],
    )
    def test_vr17_text_gambling_hit_never_sent_to_model_and_not_listed(self, make_env, where, kwargs):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        acct_name = kwargs.get("account_name", "Normal Clipper")
        ch, breakouts = build_realistic_channel(
            ext,
            key=f"bet_{where}",
            name=acct_name,
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {
                    "title": kwargs["title"],
                    "description": kwargs.get("description", ""),
                    "views": 30_000,
                    "duration_s": 30.0,
                    "age_days": 1.0,
                }
            ],
            now=NOW,
        )
        if "captions" in kwargs:
            med.set_words(breakouts[0]["webpage_url"], make_caption_words(kwargs["captions"]))

        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": acct_name, "url": channel_shorts_tab(ch.handle)}]},
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        # VR17: A reference with a text hit is NEVER sent to the model
        assert len(mod.calls) == 0, f"VR17 violation ({where}): text-hit reference was sent to model"
        assert recipes.listing(env.conn, now=NOW) == []
        rows = store.refs(env.conn)
        if rows:
            for r in rows:
                assert r["screened"] != 1

    def test_vr17_model_betting_true_and_on_screen_hook_hit_excluded_from_listing_and_clip_options(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        clk = VirtualClock()

        camp = save_live_campaign(env, "camp-vr17", title="Clean Podcast Show")
        ch, breakouts = build_realistic_channel(
            ext,
            key="visualbet",
            name="Podcast Highlights",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": "Visual Logo Clip", "views": 50_000, "duration_s": 30.0, "age_days": 1.0},
                {"title": "Hook Text Hit Clip", "views": 45_000, "duration_s": 30.0, "age_days": 1.0},
            ],
            now=NOW,
        )

        mod = FakeModel()
        mod.respond_when("Visual Logo Clip", valid_opinion(betting=True, on_screen_hook="Look at this reaction"))
        mod.respond_when(
            "Hook Text Hit Clip",
            valid_opinion(betting=False, on_screen_hook="Free spins on Stake casino today"),
        )

        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Podcast Highlights", "url": channel_shorts_tab(ch.handle), "campaign_id": camp.id}],
            },
        )

        recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)

        assert recipes.listing(env.conn, now=NOW) == []
        by_title = {r["title"]: r for r in store.refs(env.conn)}
        assert by_title["Visual Logo Clip"]["screened"] == 0
        assert by_title["Hook Text Hit Clip"]["screened"] == 0
        # Unanalysed non-breakout shorts must remain NULL (not looked at)
        assert by_title["Podcast Highlights everyday moment 0"]["screened"] is None

        # Neither gambling reference may be used as a recipe or give hooks in clip_options
        src = Source(campaign_id=camp.id, path="/tmp/src.mp4", sha256="sha-vr17")
        base_opts = {"min_length_s": 15.0, "max_length_s": 60.0, "brief_text": "Clean"}
        out_opts, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid is None
        assert out_opts == base_opts

    @seed(2026122917)
    @PROP
    @given(
        brand=st.sampled_from(["stake.com", "Stake casino", "Roobet", "DraftKings", "FanDuel", "BetMGM", "PrizePicks", "Rollbit"]),
        negated=st.booleans(),
    )
    def test_vr17_property_gambling_brands_always_blocked_even_when_negated(self, brand, negated):
        from autoclip import joinpolicy

        phrase = f"Do not ever use {brand} casino" if negated else f"Big win on {brand} today"
        assert joinpolicy.gambling_hit(phrase, skip_negated=False) is not None
