"""Integration and property tests for VR13 (bounds), VR14 (never raises), VR15 (off),
timeouts, full disk, concurrent runs, and restart-halfway recovery.

Written strictly from docs/INVARIANTS.md (VR1 to VR17) and public signatures of
autoclip.recipes.
"""
from __future__ import annotations

import errno
import sqlite3
import threading
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import db, recipes
from autoclip.recipes import store
from autoclip.research.extract import ExtractorError
from autoclip.types import Source
from recipeskit import (
    NOW,
    FakeMedia,
    FakeModel,
    FakeRecipeExtractor,
    VirtualClock,
    build_realistic_channel,
    channel_shorts_tab,
    iso,
    save_live_campaign,
    seed_recipe_ref,
    set_recipe_settings,
    valid_measured,
    valid_opinion,
)

PROP = settings(
    max_examples=25,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# ============================================================================
# VR13: Bounds (max_requests, max_model_calls, max_model_calls_day, time_budget_s,
# cache & host cooldown)
# ============================================================================
class TestVR13Bounds:
    def test_vr13_max_requests_takes_min_of_setting_and_argument(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        creators = []
        for i in range(6):
            ch, _ = build_realistic_channel(
                ext,
                key=f"reqch{i}",
                name=f"Req Channel {i}",
                usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
                breakout_specs=[{"title": f"Hit {i}", "views": 20_000, "duration_s": 30.0, "age_days": 1.0}],
                now=NOW,
            )
            creators.append({"name": f"Req Channel {i}", "url": channel_shorts_tab(ch.handle)})

        # Setting says 10, argument says 3 -> at most min(10, 3) = 3 web requests
        set_recipe_settings(env, {"enabled": True, "creators": creators, "max_requests": 10})
        res = recipes.run(
            env.conn, env.cfg, now=NOW, max_requests=3, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk
        )
        assert res["status"] == "ok"
        assert res["requests"] <= 3
        assert len(ext.calls) <= 3

        # Setting says 2, argument says 20 -> at most min(2, 20) = 2 web requests (fresh env)
        env2 = make_env(home_name="home2")
        ext2 = FakeRecipeExtractor()
        for i in range(6):
            build_realistic_channel(
                ext2,
                key=f"reqch{i}",
                name=f"Req Channel {i}",
                usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
                breakout_specs=[{"title": f"Hit {i}", "views": 20_000, "duration_s": 30.0, "age_days": 1.0}],
                now=NOW,
            )
        set_recipe_settings(env2, {"enabled": True, "creators": creators, "max_requests": 2})
        res2 = recipes.run(
            env2.conn, env2.cfg, now=NOW, max_requests=20, extractor=ext2, media=med, model=mod, sleep=clk.sleep, clock=clk
        )
        assert res2["status"] == "ok"
        assert res2["requests"] <= 2
        assert len(ext2.calls) <= 2

    def test_vr13_max_model_calls_per_run_and_per_utc_day(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        ch, _ = build_realistic_channel(
            ext,
            key="modelcap",
            name="Model Cap Creator",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": f"Breakout {i}", "views": 10_000 + i * 2000, "duration_s": 30.0, "age_days": 1.0}
                for i in range(6)
            ],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Model Cap Creator", "url": channel_shorts_tab(ch.handle)}],
                "max_model_calls": 2,
                "max_model_calls_day": 3,
            },
        )

        # Run 1: capped at max_model_calls = 2
        r1 = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert r1["status"] == "ok"
        assert r1["model_calls"] <= 2
        assert len(mod.calls) <= 2
        calls_after_r1 = len(mod.calls)

        # Run 2 same UTC day: daily cap is 3, so at most (3 - calls_after_r1) additional calls
        r2 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(hours=2),
            extractor=ext,
            media=med,
            model=mod,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r2["status"] == "ok"
        assert len(mod.calls) <= 3

        # Run 3 same UTC day: daily cap exhausted -> 0 new model calls
        calls_before_r3 = len(mod.calls)
        r3 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(hours=3),
            extractor=ext,
            media=med,
            model=mod,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r3["status"] == "ok"
        assert len(mod.calls) == calls_before_r3

        # Run 4 next UTC day: daily cap resets -> can analyze remaining breakouts (up to max_model_calls=2)
        next_day = NOW + timedelta(days=1)
        r4 = recipes.run(
            env.conn, env.cfg, now=next_day, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk
        )
        assert r4["status"] == "ok"
        assert r4["model_calls"] <= 2
        assert len(mod.calls) > calls_before_r3

    def test_vr13_time_budget_stops_starting_new_subjects_and_references(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock(start=1000.0)

        creators = []
        for i in range(5):
            ch, _ = build_realistic_channel(
                ext,
                key=f"timech{i}",
                name=f"Time Channel {i}",
                usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
                breakout_specs=[{"title": f"Timed Hit {i}", "views": 25_000, "duration_s": 30.0, "age_days": 1.0}],
                now=NOW,
            )
            creators.append({"name": f"Time Channel {i}", "url": channel_shorts_tab(ch.handle)})

        # Advance virtual clock by 60s on every web call so budget of 100s expires after 2 calls
        ext.on_call = lambda _m, _u: clk.advance(60.0)

        set_recipe_settings(env, {"enabled": True, "creators": creators, "time_budget_s": 100.0})
        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        # Must stop well before processing all 5 subjects
        assert res["subjects"] < 5

    def test_vr13_research_cache_and_rate_limit_cooldown_respected(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        ch, _ = build_realistic_channel(
            ext,
            key="cachech",
            name="Cache Creator",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[{"title": "Cached Hit", "views": 25_000, "duration_s": 30.0, "age_days": 1.0}],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Cache Creator", "url": channel_shorts_tab(ch.handle)}]},
        )

        # First run fetches from extractor and populates research_cache
        r1 = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert r1["status"] == "ok"
        first_calls = len(ext.calls)
        assert first_calls > 0

        # Immediate second run reuses research_cache -> 0 new extractor calls
        r2 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(minutes=5),
            extractor=ext,
            media=med,
            model=mod,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r2["status"] == "ok"
        assert len(ext.calls) == first_calls

        # Separate env where YouTube returns rate_limited -> host cooldown stops hammering youtube.com
        env_rl = make_env(home_name="home_rl")
        ext_rl = FakeRecipeExtractor()
        ext_rl.fail_for("youtube.com", ExtractorError("HTTP 429 Too Many Requests", kind="rate_limited"))
        set_recipe_settings(
            env_rl,
            {
                "enabled": True,
                "creators": [
                    {"name": f"RL Creator {i}", "url": f"https://www.youtube.com/@rlcreator{i}/shorts"}
                    for i in range(6)
                ],
            },
        )
        res_rl = recipes.run(
            env_rl.conn, env_rl.cfg, now=NOW, extractor=ext_rl, media=med, model=mod, sleep=clk.sleep, clock=clk
        )
        assert res_rl["status"] == "ok"
        # After first 429 trips youtube.com cooldown, remaining 5 creators must not hit extractor
        assert len(ext_rl.calls) <= 2

    @seed(20261229130)
    @PROP
    @given(
        cfg_req=st.integers(min_value=1, max_value=8),
        arg_req=st.integers(min_value=1, max_value=8),
        model_cap=st.integers(min_value=0, max_value=3),
    )
    def test_vr13_property_budgets_never_exceeded(self, tmp_path_factory, cfg_req, arg_req, model_cap):
        tmp = tmp_path_factory.mktemp("vr13p")
        home = tmp / "home"
        home.mkdir()
        (home / "profiles" / "ig1").mkdir(parents=True)
        (home / "accounts.yaml").write_text(
            '{"accounts": {"ig1": {"platform": "instagram", "niche": "podcasts", "active_hours": [0, 23]}}}'
        )
        from autoclip import config

        cfg = config.load(home=home)
        conn = db.connect(cfg)
        try:
            ext = FakeRecipeExtractor()
            med = FakeMedia()
            mod = FakeModel(default_answer=valid_opinion(betting=False))
            clk = VirtualClock()
            creators = []
            for i in range(4):
                ch, _ = build_realistic_channel(
                    ext,
                    key=f"p{i}",
                    name=f"Prop {i}",
                    usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
                    breakout_specs=[{"title": f"PHit {i}", "views": 30_000, "duration_s": 30.0, "age_days": 1.0}],
                    now=NOW,
                )
                creators.append({"name": f"Prop {i}", "url": channel_shorts_tab(ch.handle)})
            cfg.settings["recipes"] = {
                "enabled": True,
                "creators": creators,
                "max_requests": cfg_req,
                "max_model_calls": model_cap,
            }
            res = recipes.run(
                conn, cfg, now=NOW, max_requests=arg_req, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk
            )
            assert res["requests"] <= min(cfg_req, arg_req)
            assert len(ext.calls) <= min(cfg_req, arg_req)
            assert res["model_calls"] <= model_cap
            assert len(mod.calls) <= model_cap
        finally:
            conn.close()


# ============================================================================
# VR14: Never in the way (timeouts, full disk ENOSPC, corrupt DB, closed DB)
# ============================================================================
class TestVR14NeverRaises:
    def test_vr14_timeout_and_full_disk_enospc_never_raise(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        ch, breakouts = build_realistic_channel(
            ext,
            key="faulty",
            name="Faulty Channel",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": "Timeout Clip", "views": 30_000, "duration_s": 30.0, "age_days": 1.0},
                {"title": "Full Disk Clip", "views": 28_000, "duration_s": 30.0, "age_days": 1.0},
                {"title": "Healthy Clip", "views": 26_000, "duration_s": 30.0, "age_days": 1.0},
            ],
            now=NOW,
        )
        med.errors_measure[breakouts[0]["id"]] = TimeoutError("ffmpeg timed out after 120s")
        med.errors_measure[breakouts[1]["id"]] = OSError(errno.ENOSPC, "No space left on device")

        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Faulty Channel", "url": channel_shorts_tab(ch.handle)}]},
        )

        # Must NOT raise even when downloader/ffmpeg times out and disk fills up
        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert isinstance(res, dict)
        assert res["status"] in ("ok", "error")
        # Healthy clip should still succeed despite earlier clip faults
        cards = recipes.listing(env.conn, now=NOW)
        assert any(c["link"] == breakouts[2]["webpage_url"] for c in cards)

    def test_vr14_corrupt_json_and_closed_db_never_raise_on_run_score_or_clip_options(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-corrupt", title="Corrupt Row Show")
        seed_recipe_ref(env.conn, ref_id="r-badjson", subject=camp.id, campaign_id=camp.id, screened=1)
        env.conn.execute(
            "UPDATE recipe_refs SET measured_json = '{not valid json', opinion_json = '[broken' WHERE id = 'r-badjson'"
        )
        env.conn.commit()

        src = Source(campaign_id=camp.id, path="/tmp/c.mp4", sha256="sha-c")
        base_opts = {"min_length_s": 15.0, "max_length_s": 60.0, "brief_text": "Keep safe"}
        out_opts, _rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert isinstance(out_opts, dict)

        # Closed DB connection: NONE of run, score_outcomes, clip_options may raise!
        closed = sqlite3.connect(":memory:")
        closed.close()

        r_run = recipes.run(closed, env.cfg, now=NOW)
        assert isinstance(r_run, dict)
        assert r_run["status"] == "error"

        r_score = recipes.score_outcomes(closed, env.cfg, now=NOW)
        assert isinstance(r_score, int)

        out2, rid2 = recipes.clip_options(closed, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert out2 == base_opts
        assert rid2 is None



    def test_vr14_readonly_db_and_malformed_model_reply_never_raise(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-ro", title="Read Only Show")
        store.ensure(env.conn)
        env.conn.commit()

        # Malformed model reply (missing fields / wrong type) must never crash run()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        clk = VirtualClock()
        ch, _ = build_realistic_channel(
            ext,
            key="malformedmod",
            name="Malformed Model Creator",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[{"title": "Weird Reply Hit", "views": 30_000, "duration_s": 30.0, "age_days": 1.0}],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Malformed Model Creator", "url": channel_shorts_tab(ch.handle)}]},
        )

        def bad_model(_prompt, _schema, _jpeg):
            return ("not-a-dict", None)

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=bad_model, sleep=clk.sleep, clock=clk)
        assert isinstance(res, dict)
        assert res["status"] in ("ok", "error")

        # Read-only DB connection: run(), score_outcomes(), clip_options() must all never raise
        ro = sqlite3.connect(f"file:{env.cfg.db_path}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            r_ro = recipes.run(ro, env.cfg, now=NOW, extractor=ext, media=med, model=bad_model, sleep=clk.sleep, clock=clk)
            assert isinstance(r_ro, dict)
            s_ro = recipes.score_outcomes(ro, env.cfg, now=NOW)
            assert isinstance(s_ro, int)
            src = Source(campaign_id=camp.id, path="/tmp/ro.mp4", sha256="sha-ro")
            base = {"min_length_s": 12.0, "max_length_s": 90.0}
            out_ro, rid_ro = recipes.clip_options(ro, env.cfg, camp, src, dict(base), now=NOW)
            assert out_ro == base
            assert rid_ro is None
        finally:
            ro.close()


# ============================================================================
# VR15: Off (settings.recipes.enabled = False)
# ============================================================================
class TestVR15Disabled:
    def test_vr15_disabled_makes_no_requests_and_clip_options_returns_input_unchanged(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-off", title="Disabled Show")
        seed_recipe_ref(
            env.conn,
            ref_id="r-screened-off",
            subject=camp.id,
            campaign_id=camp.id,
            views=100_000,
            usual_views=2_000.0,
            ratio=50.0,
            measured=valid_measured(duration_s=25.0),
            opinion=valid_opinion(moment_kind="reveal", on_screen_hook="Huge hook"),
            screened=1,
        )

        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel()
        clk = VirtualClock()

        set_recipe_settings(
            env,
            {
                "enabled": False,
                "creators": [{"name": "Any Creator", "url": "https://www.youtube.com/@anycreator/shorts"}],
            },
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "disabled"
        assert res["requests"] == 0
        assert res["model_calls"] == 0
        assert ext.calls == []
        assert med.measure_calls == []
        assert mod.calls == []

        src = Source(campaign_id=camp.id, path="/tmp/off.mp4", sha256="sha-off")
        base_opts = {"min_length_s": 15.0, "max_length_s": 60.0, "brief_text": "Untouched"}
        out_opts, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert out_opts == base_opts
        assert rid is None


# ============================================================================
# Real-life operations: Two runs at once & Restart halfway
# ============================================================================
class TestRealLifeConcurrencyAndRestart:
    def test_two_runs_at_once_do_not_crash_or_duplicate_rows(self, make_env):
        env = make_env()
        ext1 = FakeRecipeExtractor()
        ext2 = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))

        for ext in (ext1, ext2):
            ch, _ = build_realistic_channel(
                ext,
                key="concurrentch",
                name="Concurrent Creator",
                usual_view_list=[1000, 1100, 1200, 900, 1000, 1050],
                breakout_specs=[
                    {"title": "Concurrent Hit 1", "views": 30_000, "duration_s": 30.0, "age_days": 1.0},
                    {"title": "Concurrent Hit 2", "views": 25_000, "duration_s": 28.0, "age_days": 1.0},
                ],
                now=NOW,
            )

        set_recipe_settings(
            env,
            {"enabled": True, "creators": [{"name": "Concurrent Creator", "url": channel_shorts_tab("@concurrentch")}]},
        )

        # Ensure schema exists before concurrent connections race
        store.ensure(env.conn)
        env.conn.commit()

        results: list[dict] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker(ext_inst):
            c = db.connect(env.cfg)
            clk = VirtualClock()
            try:
                barrier.wait(timeout=5.0)
                r = recipes.run(c, env.cfg, now=NOW, extractor=ext_inst, media=med, model=mod, sleep=clk.sleep, clock=clk)
                results.append(r)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                c.close()

        t1 = threading.Thread(target=worker, args=(ext1,))
        t2 = threading.Thread(target=worker, args=(ext2,))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)

        assert errors == []
        assert len(results) == 2
        # No duplicate (subject, url) rows and both breakouts are cleanly stored
        rows = store.refs(env.conn)
        pairs = [(r["subject"], r["url"]) for r in rows]
        assert len(pairs) == len(set(pairs))
        cards = recipes.listing(env.conn, now=NOW)
        assert len(cards) == 2

    def test_restart_halfway_keeps_existing_analysis_and_finishes_remaining_breakouts(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        clk = VirtualClock()

        ch, breakouts = build_realistic_channel(
            ext,
            key="restartch",
            name="Restart Creator",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": "First Breakout", "views": 40_000, "duration_s": 30.0, "age_days": 1.0},
                {"title": "Second Breakout", "views": 30_000, "duration_s": 28.0, "age_days": 1.0},
            ],
            now=NOW,
        )
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Restart Creator", "url": channel_shorts_tab(ch.handle)}],
                "max_model_calls": 1,  # Run 1 stops after analysing the first breakout
            },
        )

        mod1 = FakeModel(default_answer=valid_opinion(why="First run analysis", betting=False))
        r1 = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod1, sleep=clk.sleep, clock=clk)
        assert r1["status"] == "ok"
        assert len(mod1.calls) == 1
        cards_mid = recipes.listing(env.conn, now=NOW)
        assert len(cards_mid) == 1
        first_done_id = cards_mid[0]["id"]

        # Restart (Run 2) with a fresh model budget: must preserve first analysis without re-calling model on it,
        # and finish the second breakout!
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Restart Creator", "url": channel_shorts_tab(ch.handle)}],
                "max_model_calls": 4,
            },
        )
        mod2 = FakeModel(default_answer=valid_opinion(why="Second run analysis", betting=False))
        r2 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(hours=1),
            extractor=ext,
            media=med,
            model=mod2,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r2["status"] == "ok"
        # Only the unfinished breakout should be sent to the model on restart
        assert len(mod2.calls) == 1
        cards_after = recipes.listing(env.conn, now=NOW + timedelta(hours=1))
        assert len(cards_after) == 2
        by_id = {c["id"]: c for c in cards_after}
        assert by_id[first_done_id]["opinion"]["why"] == "First run analysis"
