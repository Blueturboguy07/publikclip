"""Integration and property tests for VR5, VR9, VR10, VR11, VR12, VR16, VR17,
and app status fields (status.research.recipes and listing()).

Written strictly from docs/INVARIANTS.md (VR1 to VR17) and public signatures of
autoclip.recipes and autoclip.appdata.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appdata, db, recipes
from autoclip.recipes import rules, store
from autoclip.types import ClipRecord, Source
from recipeskit import (
    NOW,
    iso,
    save_live_campaign,
    seed_recipe_ref,
    set_recipe_settings,
    valid_measured,
    valid_opinion,
    watch_url,
)

PROP = settings(
    max_examples=50,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def _seed_post_and_metrics(
    conn,
    *,
    clip_id: str,
    campaign_id: str,
    account_id: str,
    posted_at,
    readings: list[tuple[float, int]],
    source_sha: str = "sha-learn",
    post_url: str | None = None,
) -> int:
    """Insert a clip, published post, and metric view readings at posted_at + delta_h."""
    conn.execute(
        "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (source_sha, campaign_id, f"/tmp/{source_sha}.mp4", iso(posted_at)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (clip_id, campaign_id, source_sha, f"/tmp/{clip_id}.mp4", "{}", 85.0, "posted", iso(posted_at)),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
        "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            clip_id,
            account_id,
            "instagram",
            f"idem-{clip_id}",
            "published",
            post_url or f"https://www.instagram.com/reel/{clip_id}/",
            clip_id,
            1,
            1,
            iso(posted_at),
        ),
    )
    pid = cur.lastrowid
    for delta_h, views in readings:
        ts = iso(posted_at + timedelta(hours=delta_h))
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
            (pid, ts, views, 10, 2, "scrape"),
        )
    conn.commit()
    return pid


# ============================================================================
# VR5 & VR9: Ranking, tie-breaking, clip_options, VOD offset shift, hooks
# ============================================================================
class TestVR5AndVR9ClipOptions:
    def test_vr5_listing_and_clip_options_order_by_rank_key_and_url_tiebreak(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-order", title="Order Show")
        set_recipe_settings(env, {"enabled": True})
        subj_key = recipes.subjects(env.conn, env.cfg, NOW)[0]["key"]

        # Two equal ratios (8.0) with default weight 1.0 -> tie broken by URL ascending
        seed_recipe_ref(
            env.conn,
            ref_id="ref-z",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=zzzzzzzzzzz",
            views=40_000,
            usual_views=5_000.0,
            ratio=8.0,
            measured=valid_measured(duration_s=28.0),
            opinion=valid_opinion(moment_kind="joke", on_screen_hook="Z hook"),
            screened=1,
        )
        seed_recipe_ref(
            env.conn,
            ref_id="ref-a",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=aaaaaaaaaaa",
            views=40_000,
            usual_views=5_000.0,
            ratio=8.0,
            measured=valid_measured(duration_s=36.0),
            opinion=valid_opinion(moment_kind="reveal", on_screen_hook="A hook"),
            screened=1,
        )
        # Higher ratio (16.0) must win first
        seed_recipe_ref(
            env.conn,
            ref_id="ref-top",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=mmmmmmmmmmm",
            views=80_000,
            usual_views=5_000.0,
            ratio=16.0,
            measured=valid_measured(duration_s=40.0),
            opinion=valid_opinion(moment_kind="clutch", on_screen_hook="Top hook"),
            screened=1,
        )

        cards = recipes.listing(env.conn, now=NOW)
        assert [c["id"] for c in cards] == ["ref-top", "ref-a", "ref-z"]

        src = Source(campaign_id=camp.id, path="/tmp/s.mp4", sha256="sha-order")
        opts = {"min_length_s": 12.0, "max_length_s": 90.0, "brief_text": "Show brief.", "sfx": False}
        out, chosen_id = recipes.clip_options(env.conn, env.cfg, camp, src, opts, now=NOW)
        assert chosen_id == "ref-top"
        # Duration 40s -> [30, 50]
        assert out["min_length_s"] == pytest.approx(30.0)
        assert out["max_length_s"] == pytest.approx(50.0)
        assert out["sfx"] is False
        assert out["brief_text"].startswith("Show brief.")

    def test_vr9_clip_options_adds_matched_moment_hints_shifted_by_vod_offset(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-vod", title="VOD Streamer")
        set_recipe_settings(env, {"enabled": True})
        subj_key = recipes.subjects(env.conn, env.cfg, NOW)[0]["key"]

        long_url = "https://www.youtube.com/watch?v=LONGVOD1234"
        sha = "sha-vod-slice"
        env.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, camp.id, "/tmp/vod_slice.mp4", iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            (sha, camp.id, long_url, iso(NOW)),
        )
        # Seed TV7 VOD stretch metadata with 600s offset into the long video
        db.kv_set(
            env.conn,
            f"source_meta:{sha}",
            json.dumps(
                {
                    "vod_source_id": "vod-1",
                    "vod_offset_s": 600.0,
                    "vod_end_s": 900.0,
                    "vod_duration_s": 3600.0,
                    "origin_url": long_url,
                }
            ),
        )
        env.conn.commit()

        seed_recipe_ref(
            env.conn,
            ref_id="ref-match",
            subject=subj_key,
            campaign_id=camp.id,
            url=watch_url("MATCHREF111"),
            views=50_000,
            usual_views=5_000.0,
            ratio=10.0,
            measured=valid_measured(duration_s=30.0),
            opinion=valid_opinion(moment_kind="reaction", on_screen_hook="Unbelievable ending here"),
            match_video=long_url,
            match_start_s=720.0,
            match_end_s=750.0,
            match_share=0.8,
            screened=1,
        )
        # Unscreened ref on same video must NOT leak hints or hooks
        seed_recipe_ref(
            env.conn,
            ref_id="ref-unscreened",
            subject=subj_key,
            campaign_id=camp.id,
            url=watch_url("UNSCRREF222"),
            views=90_000,
            usual_views=5_000.0,
            ratio=18.0,
            measured=valid_measured(duration_s=25.0),
            opinion=valid_opinion(on_screen_hook="Betting hook must not leak", betting=True),
            match_video=long_url,
            match_start_s=100.0,
            match_end_s=125.0,
            match_share=0.9,
            screened=0,
        )

        src = Source(campaign_id=camp.id, path="/tmp/vod_slice.mp4", sha256=sha)
        base_opts = {
            "min_length_s": 15.0,
            "max_length_s": 60.0,
            "caption_presets": ["classic", "viral_gold", "hormozi"],
            "brief_text": "Campaign brief.",
            "moment_hints": [{"start_s": 10.0, "end_s": 30.0}],
        }
        out, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid == "ref-match"
        assert out["moment_hints"][0] == {"start_s": 10.0, "end_s": 30.0}
        assert len(out["moment_hints"]) == 2
        hint = out["moment_hints"][1]
        # Match [720, 750] shifted by source VOD offset 600s -> [120, 150]
        assert hint["start_s"] == pytest.approx(120.0)
        assert hint["end_s"] == pytest.approx(150.0)
        assert "Betting hook must not leak" not in out.get("reference_hooks", [])
        assert sorted(out["caption_presets"]) == sorted(base_opts["caption_presets"])


# ============================================================================
# VR10: One source moment once (refuse_clip + record_use)
# ============================================================================
class TestVR10OneSourceMomentOnce:
    def test_vr10_refuse_clip_checks_existing_clips_before_recipe_tables_exist(self, make_env):
        # Fresh DB where recipes.run() / store.ensure() has not yet created recipe tables
        env = make_env()
        camp = save_live_campaign(env, "camp-fresh-vr10", title="Fresh Show")
        env.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            ("sha-f", camp.id, "/tmp/f.mp4", iso(NOW)),
        )
        env.conn.commit()
        db.save_clip(
            env.conn,
            ClipRecord(
                id="clip-existing",
                campaign_id=camp.id,
                source_sha256="sha-f",
                path="/tmp/e.mp4",
                segments=[{"start": 50.0, "end": 80.0}],
            ),
            status="ready",
        )
        src = Source(campaign_id=camp.id, path="/tmp/f.mp4", sha256="sha-f")
        assert recipes.refuse_clip(env.conn, src, camp, [{"start": 60.0, "end": 90.0}], "Fresh", "rec-1") is not None

    def test_vr10_clips_with_db_rows_enforce_all_four_combinations_and_cross_video(self, make_env):
        """Verifies all 4 (x in M, y in M) combinations when earlier clips exist in both clips and recipe_uses."""
        env = make_env()
        store.ensure(env.conn)
        camp1 = save_live_campaign(env, "camp-v1", title="Show V1")
        camp2 = save_live_campaign(env, "camp-v2", title="Show V2")
        long_url = "https://www.youtube.com/watch?v=SHAREDLONGV"
        for sha, cid in (("sha-va", camp1.id), ("sha-vb", camp2.id), ("sha-vother", camp1.id)):
            env.conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                (sha, cid, f"/tmp/{sha}.mp4", iso(NOW)),
            )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-va", camp1.id, long_url, iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-vb", camp2.id, long_url, iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-vother", camp1.id, "https://www.youtube.com/watch?v=DIFFLONGVVV", iso(NOW)),
        )
        env.conn.commit()
        src_a = Source(campaign_id=camp1.id, path="/tmp/sha-va.mp4", sha256="sha-va")
        src_b = Source(campaign_id=camp2.id, path="/tmp/sha-vb.mp4", sha256="sha-vb")
        src_other = Source(campaign_id=camp1.id, path="/tmp/sha-vother.mp4", sha256="sha-vother")

        # Excluded earlier clip on [100, 130] does not block
        db.save_clip(
            env.conn,
            ClipRecord(id="c-ex", campaign_id=camp1.id, source_sha256="sha-va", path="/tmp/ex.mp4", segments=[{"start": 100.0, "end": 130.0}]),
            status="excluded",
        )
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 105.0, "end": 135.0}], "Fresh", "rec-1") is None

        # Ready non-recipe clip on [200, 230]: blocks recipe x, allows non-recipe x
        db.save_clip(
            env.conn,
            ClipRecord(id="c-plain", campaign_id=camp1.id, source_sha256="sha-va", path="/tmp/pl.mp4", segments=[{"start": 200.0, "end": 230.0}]),
            status="ready",
        )
        assert recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 225.0, "end": 255.0}], "Fresh", "rec-1") is not None
        assert recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 225.0, "end": 255.0}], "Fresh", None) is None

        # Ready recipe clip on [300, 330] (both clips row and record_use): blocks BOTH recipe x and non-recipe x
        vkey = recipes.video_key(env.conn, "sha-va")
        db.save_clip(
            env.conn,
            ClipRecord(id="c-rec", campaign_id=camp1.id, source_sha256="sha-va", path="/tmp/rc.mp4", segments=[{"start": 300.0, "end": 330.0}]),
            status="ready",
        )
        recipes.record_use(env.conn, "c-rec", "rec-1", camp1.id, vkey, [{"start": 300.0, "end": 330.0}])
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 320.0, "end": 350.0}], "Fresh", "rec-1") is not None
        assert recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 320.0, "end": 350.0}], "Fresh", None) is not None
        # Disjoint interval on same video or same interval on different video -> allowed
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 400.0, "end": 430.0}], "Fresh", "rec-1") is None
        assert recipes.refuse_clip(env.conn, src_other, camp1, [{"start": 300.0, "end": 330.0}], "Fresh", "rec-1") is None

    def test_vr10_all_four_recipe_combinations_and_excluded_status(self, make_env):
        env = make_env()
        store.ensure(env.conn)
        camp1 = save_live_campaign(env, "camp-1", title="Show One")
        camp2 = save_live_campaign(env, "camp-2", title="Show Two")
        long_url = "https://www.youtube.com/watch?v=SHAREDLONG1"

        # Two different sources that originate from the SAME long video URL
        for sha, cid in (("sha-a", camp1.id), ("sha-b", camp2.id), ("sha-other-vid", camp1.id)):
            env.conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                (sha, cid, f"/tmp/{sha}.mp4", iso(NOW)),
            )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-a", camp1.id, long_url, iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-b", camp2.id, long_url, iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            ("sha-other-vid", camp1.id, "https://www.youtube.com/watch?v=OTHERLONG22", iso(NOW)),
        )
        env.conn.commit()

        src_a = Source(campaign_id=camp1.id, path="/tmp/sha-a.mp4", sha256="sha-a")
        src_b = Source(campaign_id=camp2.id, path="/tmp/sha-b.mp4", sha256="sha-b")
        src_other = Source(campaign_id=camp1.id, path="/tmp/sha-other-vid.mp4", sha256="sha-other-vid")

        # Seed an earlier EXCLUDED non-recipe clip on [100, 130]: must NOT block a new recipe clip
        db.save_clip(
            env.conn,
            ClipRecord(
                id="clip-excl",
                campaign_id=camp1.id,
                source_sha256="sha-a",
                path="/tmp/clip-excl.mp4",
                segments=[{"start": 100.0, "end": 130.0}],
            ),
            status="excluded",
        )
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 102.0, "end": 132.0}], "Fresh text", "rec-1") is None

        # Seed an earlier READY non-recipe clip y on [200, 230]
        db.save_clip(
            env.conn,
            ClipRecord(
                id="clip-plain-1",
                campaign_id=camp1.id,
                source_sha256="sha-a",
                path="/tmp/clip-plain-1.mp4",
                segments=[{"start": 200.0, "end": 230.0}],
            ),
            status="ready",
        )
        # x in M (recipe_id set), y not in M -> REFUSED (even from a different campaign on same long video!)
        reason_xy = recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 225.0, "end": 255.0}], "New overlay", "rec-1")
        assert reason_xy is not None

        # x not in M, y not in M -> ALLOWED (VR10 does not alter non-recipe vs non-recipe)
        assert recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 225.0, "end": 255.0}], "New overlay", None) is None

        # Record a recipe clip y2 on [300, 330] (simulating clip 1 in a batch)
        vkey = recipes.video_key(env.conn, "sha-a")
        assert vkey == long_url
        recipes.record_use(env.conn, "clip-rec-1", "rec-1", camp1.id, vkey, [{"start": 300.0, "end": 330.0}])

        # Second clip in same batch with overlapping moment [320, 350]:
        # x in M, y in M -> REFUSED
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 320.0, "end": 350.0}], "Different text", "rec-1") is not None
        # x not in M, y in M -> REFUSED
        assert recipes.refuse_clip(env.conn, src_b, camp2, [{"start": 320.0, "end": 350.0}], "Different text", None) is not None
        # Non-overlapping moment [400, 430] on same video -> ALLOWED
        assert recipes.refuse_clip(env.conn, src_a, camp1, [{"start": 400.0, "end": 430.0}], "Different text", "rec-1") is None
        # Same timestamps [300, 330] on a DIFFERENT long video -> ALLOWED
        assert recipes.refuse_clip(env.conn, src_other, camp1, [{"start": 300.0, "end": 330.0}], "Different text", "rec-1") is None

    @seed(20261229100)
    @PROP
    @given(
        intervals=st.lists(
            st.tuples(
                st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False),
                st.floats(min_value=2.0, max_value=40.0, allow_nan=False, allow_infinity=False),
            ),
            min_size=2,
            max_size=8,
        )
    )
    def test_vr10_property_batch_keeps_pairwise_disjoint_moments(self, intervals):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(db.SCHEMA)
            store.ensure(conn)
            camp = save_live_campaign_on_conn(conn, "camp-prop")
            conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                ("sha-p", camp.id, "/tmp/p.mp4", iso(NOW)),
            )
            conn.commit()
            src = Source(campaign_id=camp.id, path="/tmp/p.mp4", sha256="sha-p")
            vkey = recipes.video_key(conn, "sha-p")

            kept: list[tuple[float, float]] = []
            for idx, (s, dur) in enumerate(intervals):
                e = s + dur
                segs = [{"start": s, "end": e}]
                refused = recipes.refuse_clip(conn, src, camp, segs, f"Original text {idx}", "rec-prop")
                has_clash = any(rules.same_moment((s, e), prev) for prev in kept)
                if has_clash:
                    assert refused is not None
                else:
                    assert refused is None
                    recipes.record_use(conn, f"clip-{idx}", "rec-prop", camp.id, vkey, segs)
                    kept.append((s, e))
        finally:
            conn.close()


def save_live_campaign_on_conn(conn, cid: str):
    from conftest import make_campaign

    c = make_campaign(
        id=cid,
        source="contentrewards",
        title=f"Show {cid}",
        url=f"https://www.contentrewards.com/c/{cid}",
        ends_at=iso(NOW + timedelta(days=30)),
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        status="open",
    )
    db.save_campaign(conn, c, status="open")
    conn.commit()
    return c


# ============================================================================
# VR11: Own words (integration via refuse_clip)
# ============================================================================
class TestVR11OwnWordsIntegration:
    def test_vr11_refuses_recipe_clip_copying_reference_words_and_allows_original(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-words", title="Story Show")
        seed_recipe_ref(
            env.conn,
            ref_id="ref-words-1",
            subject=camp.id,
            campaign_id=camp.id,
            title="You will never guess what happened next in that room",
            measured=valid_measured(hook_words="Wait until the third round starts now"),
            opinion=valid_opinion(on_screen_hook="She froze right there", betting=False),
            screened=1,
        )
        env.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            ("sha-w", camp.id, "/tmp/w.mp4", iso(NOW)),
        )
        env.conn.commit()
        src = Source(campaign_id=camp.id, path="/tmp/w.mp4", sha256="sha-w")

        # Exact 4-word on-screen hook copied -> REFUSED
        assert (
            recipes.refuse_clip(
                env.conn, src, camp, [{"start": 10.0, "end": 40.0}], "Whoa, she froze right there!", "ref-words-1"
            )
            is not None
        )
        # 5 consecutive words copied from reference -> REFUSED
        assert (
            recipes.refuse_clip(
                env.conn,
                src,
                camp,
                [{"start": 10.0, "end": 40.0}],
                "Honestly wait until the third round starts right away",
                "ref-words-1",
            )
            is not None
        )
        # Original words -> ALLOWED
        assert (
            recipes.refuse_clip(
                env.conn,
                src,
                camp,
                [{"start": 10.0, "end": 40.0}],
                "Founder explains why the launch stalled",
                "ref-words-1",
            )
            is None
        )
        # Non-recipe clip (recipe_id=None) -> not blocked by VR11
        assert (
            recipes.refuse_clip(
                env.conn, src, camp, [{"start": 10.0, "end": 40.0}], "She froze right there", None
            )
            is None
        )


# ============================================================================
# VR12: Learning (score_outcomes, 48h window, 5-post baseline, once-only, 0.75 cutoff)
# ============================================================================
class TestVR12LearningIntegration:
    def test_vr12_scores_first_reading_at_least_48h_after_post_once_and_drops_below_0_75(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-learn", title="Learning Show")
        set_recipe_settings(env, {"enabled": True})
        subj_key = recipes.subjects(env.conn, env.cfg, NOW)[0]["key"]

        seed_recipe_ref(
            env.conn,
            ref_id="rec-bad",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=BADRECIPE11",
            views=80_000,
            usual_views=5_000.0,
            ratio=16.0,
            measured=valid_measured(duration_s=30.0),
            opinion=valid_opinion(moment_kind="reveal"),
            screened=1,
        )
        seed_recipe_ref(
            env.conn,
            ref_id="rec-backup",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=BACKUPREC22",
            views=25_000,
            usual_views=5_000.0,
            ratio=5.0,
            measured=valid_measured(duration_s=45.0),
            opinion=valid_opinion(moment_kind="joke"),
            screened=1,
        )

        # Seed 5 baseline posts on account ig1 with median latest views = 4000
        baseline_views = [3000, 3500, 4000, 4500, 5000]
        for i, bv in enumerate(baseline_views):
            _seed_post_and_metrics(
                env.conn,
                clip_id=f"base-{i}",
                campaign_id=camp.id,
                account_id="ig1",
                posted_at=NOW - timedelta(days=10 + i),
                readings=[(24.0, bv // 2), (72.0, bv)],  # latest reading is bv
                source_sha=f"sha-base-{i}",
            )

        # Clip 1: only has a reading at 36h (< 48h) -> MUST NOT be scored yet
        t_post = NOW - timedelta(days=5)
        _seed_post_and_metrics(
            env.conn,
            clip_id="rec-early",
            campaign_id=camp.id,
            account_id="ig1",
            posted_at=t_post,
            readings=[(12.0, 50), (36.0, 100)],
            source_sha="sha-re-0",
        )
        recipes.record_use(env.conn, "rec-early", "rec-bad", camp.id, "vid-e", [{"start": 0.0, "end": 30.0}])
        assert recipes.score_outcomes(env.conn, env.cfg, now=NOW) == 0
        assert store.scores(env.conn, "rec-bad") == []

        # Clip 2: has readings at 24h (100 views), 48h (8000 views), 72h (32000 views)
        # Other posts of ig1 are base-0..4 ([3000, 3500, 4000, 4500, 5000]) plus rec-early (100) -> median 3750.0.
        # MUST use FIRST reading >= 48h (8000 / 3750.0), NOT 24h and NOT 72h!
        pid2 = _seed_post_and_metrics(
            env.conn,
            clip_id="rec-first48",
            campaign_id=camp.id,
            account_id="ig1",
            posted_at=t_post,
            readings=[(24.0, 100), (48.0, 8000), (72.0, 32000)],
            source_sha="sha-re-1",
        )
        recipes.record_use(env.conn, "rec-first48", "rec-backup", camp.id, "vid-f48", [{"start": 0.0, "end": 30.0}])
        assert recipes.score_outcomes(env.conn, env.cfg, now=NOW) == 1
        sc = store.scores(env.conn, "rec-backup")
        assert len(sc) == 1
        expected_s = rules.outcome_score(8000.0 / 3750.0)
        assert sc[0] == pytest.approx(expected_s, abs=1e-6)

        # Scoring again after adding an even higher metric must NOT re-score (scored once!)
        env.conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
            (pid2, iso(t_post + timedelta(hours=120)), 500_000, 100, 10, "scrape"),
        )
        env.conn.commit()
        assert recipes.score_outcomes(env.conn, env.cfg, now=NOW) == 0
        assert store.scores(env.conn, "rec-backup")[0] == pytest.approx(expected_s, abs=1e-6)

        # Now give rec-bad 6 terrible clips (0 views at 48h -> s = -1.0 each -> w < 0.75)
        for i in range(6):
            cid = f"bad-use-{i}"
            _seed_post_and_metrics(
                env.conn,
                clip_id=cid,
                campaign_id=camp.id,
                account_id="ig1",
                posted_at=NOW - timedelta(days=4),
                readings=[(49.0, 0)],
                source_sha=f"sha-bad-{i}",
            )
            recipes.record_use(env.conn, cid, "rec-bad", camp.id, f"vid-bad-{i}", [{"start": 0.0, "end": 25.0}])

        newly = recipes.score_outcomes(env.conn, env.cfg, now=NOW)
        assert newly == 6
        assert rules.weight(store.scores(env.conn, "rec-bad")) < 0.75

        # clip_options must now skip rec-bad (w < 0.75) and select rec-backup!
        src = Source(campaign_id=camp.id, path="/tmp/newsrc.mp4", sha256="sha-newsrc")
        _, chosen = recipes.clip_options(
            env.conn, env.cfg, camp, src, {"min_length_s": 12.0, "max_length_s": 90.0}, now=NOW
        )
        assert chosen == "rec-backup"

    def test_vr12_does_not_score_with_fewer_than_five_other_posts_or_zero_median(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-small-acct", title="New Account Show")
        seed_recipe_ref(env.conn, ref_id="rec-new", subject=camp.id, campaign_id=camp.id, screened=1)

        # Only 4 other posts on account ig2 (< 5 required)
        for i in range(4):
            _seed_post_and_metrics(
                env.conn,
                clip_id=f"ig2-other-{i}",
                campaign_id=camp.id,
                account_id="ig2",
                posted_at=NOW - timedelta(days=8 + i),
                readings=[(60.0, 2000)],
                source_sha=f"sha-ig2-{i}",
            )
        _seed_post_and_metrics(
            env.conn,
            clip_id="ig2-target",
            campaign_id=camp.id,
            account_id="ig2",
            posted_at=NOW - timedelta(days=4),
            readings=[(50.0, 10_000)],
            source_sha="sha-ig2-t",
        )
        recipes.record_use(env.conn, "ig2-target", "rec-new", camp.id, "vid-ig2", [{"start": 0.0, "end": 20.0}])
        assert recipes.score_outcomes(env.conn, env.cfg, now=NOW) == 0
        assert store.scores(env.conn, "rec-new") == []

        # Account yt1 has 5 other posts, ALL with 0 views -> U = 0 -> ratio undefined -> nothing stored
        for i in range(5):
            _seed_post_and_metrics(
                env.conn,
                clip_id=f"yt1-zero-{i}",
                campaign_id=camp.id,
                account_id="yt1",
                posted_at=NOW - timedelta(days=8 + i),
                readings=[(60.0, 0)],
                source_sha=f"sha-yt1-{i}",
            )
        _seed_post_and_metrics(
            env.conn,
            clip_id="yt1-target",
            campaign_id=camp.id,
            account_id="yt1",
            posted_at=NOW - timedelta(days=4),
            readings=[(50.0, 5000)],
            source_sha="sha-yt1-t",
        )
        recipes.record_use(env.conn, "yt1-target", "rec-new", camp.id, "vid-yt1", [{"start": 0.0, "end": 20.0}])
        assert recipes.score_outcomes(env.conn, env.cfg, now=NOW) == 0
        assert store.scores(env.conn, "rec-new") == []


# ============================================================================
# App fields: status.research.recipes and read-only listing()
# ============================================================================
class TestAppFieldsAndReadOnlyListing:
    def test_status_research_recipes_absent_when_none_and_full_schema_when_present(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-app", title="App Display Show")

        # When there is no screened breakout, status.research.recipes key MUST be absent
        status_empty: dict = {}
        appdata.add(status_empty, env.conn, env.cfg, NOW, [camp])
        assert "recipes" not in status_empty.get("research", {})

        # Unscreened (NULL) and rejected (0) breakouts still leave recipes key absent
        seed_recipe_ref(env.conn, ref_id="r-null", subject=camp.id, campaign_id=camp.id, screened=None, opinion=None, opinion_model=None)
        seed_recipe_ref(env.conn, ref_id="r-fail", subject=camp.id, campaign_id=camp.id, screened=0)
        status_unscreened: dict = {}
        appdata.add(status_unscreened, env.conn, env.cfg, NOW, [camp])
        assert "recipes" not in status_unscreened.get("research", {})

        # Seed a screened breakout + a posted clip that used it
        seed_recipe_ref(
            env.conn,
            ref_id="r-good",
            subject=camp.id,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=GOODAPP1234",
            views=75_000,
            usual_views=5_000.0,
            ratio=15.0,
            match_video="https://www.youtube.com/watch?v=LONGSRC1234",
            match_start_s=120.0,
            match_end_s=154.0,
            match_share=0.75,
            screened=1,
        )
        _seed_post_and_metrics(
            env.conn,
            clip_id="clip-app-1",
            campaign_id=camp.id,
            account_id="ig1",
            posted_at=NOW - timedelta(days=3),
            readings=[(50.0, 9500)],
            source_sha="sha-app-1",
            post_url="https://www.instagram.com/reel/APP1/",
        )
        recipes.record_use(env.conn, "clip-app-1", "r-good", camp.id, "https://www.youtube.com/watch?v=LONGSRC1234", [{"start": 120.0, "end": 154.0}])

        # listing() MUST work on a strictly read-only SQLite connection (never writes)
        ro = sqlite3.connect(f"file:{env.cfg.db_path}?mode=ro", uri=True)
        ro.row_factory = sqlite3.Row
        try:
            cards = recipes.listing(ro, limit=30, now=NOW)
        finally:
            ro.close()

        assert len(cards) == 1
        card = cards[0]
        expected_top = {
            "id",
            "subject",
            "campaign_id",
            "thumbnail_url",
            "link",
            "account",
            "platform",
            "views",
            "times_usual",
            "usual_views",
            "age_days",
            "read_at",
            "moment",
            "style",
            "opinion",
            "weight",
            "used_by",
        }
        assert expected_top <= set(card.keys())
        assert card["moment"] == {
            "video": "https://www.youtube.com/watch?v=LONGSRC1234",
            "start_s": 120.0,
            "end_s": 154.0,
        }
        expected_style = {"duration_s", "cuts_per_10s", "first_cut_s", "silence_ratio", "loudness_lufs", "hook_words"}
        assert expected_style <= set(card["style"].keys())
        expected_opinion = {
            "first_second",
            "on_screen_hook",
            "moment_kind",
            "caption_style",
            "zooms",
            "inserts",
            "sound",
            "why",
            "model",
        }
        assert expected_opinion <= set(card["opinion"].keys())
        assert len(card["used_by"]) == 1
        assert card["used_by"][0]["clip_id"] == "clip-app-1"
        assert card["used_by"][0]["account"] == "ig1"
        assert card["used_by"][0]["url"] == "https://www.instagram.com/reel/APP1/"
        assert card["used_by"][0]["views"] == 9500

        # Check via appdata.add as well
        status_full: dict = {}
        appdata.add(status_full, env.conn, env.cfg, NOW, [camp])
        app_recipes = status_full.get("research", {}).get("recipes")
        assert isinstance(app_recipes, list) and len(app_recipes) == 1
        assert app_recipes[0]["id"] == "r-good"

    def test_listing_caps_at_30_even_with_more_screened_breakouts(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-many", title="Many Recipes")
        for i in range(35):
            seed_recipe_ref(
                env.conn,
                ref_id=f"ref-{i:02d}",
                subject=camp.id,
                campaign_id=camp.id,
                url=f"https://www.youtube.com/watch?v=MANY{i:07d}",
                views=10_000 + i * 1000,
                usual_views=1_000.0,
                ratio=10.0 + i,
                screened=1,
            )
        cards = recipes.listing(env.conn, now=NOW)
        assert len(cards) == 30
        # Best first (highest ratio first)
        assert cards[0]["id"] == "ref-34"
        assert cards[-1]["id"] == "ref-05"
