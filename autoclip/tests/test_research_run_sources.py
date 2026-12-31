"""research.run, kind source (RESEARCH.md 6.3, 6.4, 6.5, 6.6, 6.10, 8.1; AC-1, AC-6, AC-9, E4, E11 to E18, E32).

Worlds are fake yt-dlp channels (researchkit): one channel per worked example so that no candidate leaks into another
candidate's baseline set. Every expected number comes from the tables of the spec.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (ALLOW_LIST, NOW, SECRET_MARKERS, SPEC_RATES, TOUR_URL, FakeExtractor, add_case_channel, add_tour_world, attr,
                         hours, insert_suggestion, iso, make_channel, make_info, moment_tuple, no_dash, parse_ts, sid,
                         watch_url)

BIG_BUDGET = {"per_campaign_requests": 500, "max_requests_per_run": 500}
A_REASON = "70 views an hour, 7.0x this channel's usual pace, posted 2 days ago."


def case_env(renv_factory, key, cand, *, rates=SPEC_RATES, research=None, base_age_h=100):
    env = renv_factory(research=research)
    fx = FakeExtractor(env.vt)
    w = add_case_channel(fx, key, cand, rates=rates, base_age_h=base_age_h)
    env.add_campaign("cr-1", urls=[w.url])
    return env, fx, w


def row_of(env, w):
    return env.suggestions("cr-1", kind="source").get(w.cand_url)


# ---------------------------------------------------------------------------------------------------------------
# AC-1 / AC-6 through the whole run: worked examples A to E and F
# ---------------------------------------------------------------------------------------------------------------
CASES = {
    "A": dict(cand=dict(age_h=48, views=3360), score=30.0, vph=70.0, ratio=7.0, age=48.0, rising=1.0, conf=1.0, length=1.0,
              recency=1.0, vel=3.0, n=7, reason=A_REASON),
    "B": dict(cand=dict(age_h=408, views=28560), score=15.0, vph=70.0, ratio=7.0, age=408.0, rising=1.0, conf=1.0,
              length=1.0, recency=0.5, vel=3.0, n=7,
              reason="70 views an hour, 7.0x this channel's usual pace, posted 17 days ago."),
    "C": dict(cand=dict(age_h=12, views=1200, dur=1000), rates=(), score=34.03, vph=100.0, ratio=50.0, age=12.0, rising=1.0,
              conf=0.6, length=1.0, recency=1.0, vel=5.6724, n=0,
              reason="100 views an hour, 50.0x this channel's usual pace, posted 12 hours ago. "
                     "Few past videos to compare with, so treat this as a guess."),
    "E": dict(cand=dict(age_h=48, views=3360, dur=600), score=24.0, vph=70.0, ratio=7.0, age=48.0, rising=1.0, conf=1.0,
              length=0.8, recency=1.0, vel=3.0, n=7, reason=A_REASON),
    "F": dict(cand=dict(age_h=24, views=3600), rates=(100, 100, 100, 100, 100), score=13.22, vph=150.0, ratio=1.5, age=24.0,
              rising=1.0, conf=1.0, length=1.0, recency=1.0, vel=1.3219, n=5,
              reason="150 views an hour, 1.5x this channel's usual pace, posted 24 hours ago."),
    "J300": dict(cand=dict(age_h=48, views=3360, dur=300), score=24.0, vph=70.0, ratio=7.0, age=48.0, rising=1.0, conf=1.0,
                 length=0.8, recency=1.0, vel=3.0, n=7, reason=A_REASON),
}


@pytest.mark.parametrize("name", list(CASES))
def test_ac1_worked_examples_through_a_run(renv_factory, name):
    c = CASES[name]
    env, fx, w = case_env(renv_factory, name.lower(), c["cand"], rates=c.get("rates", SPEC_RATES))
    res = env.run(fx)
    row = row_of(env, w)
    assert row is not None, f"case {name} must be suggested"
    assert row.score == c["score"]
    assert row.reason == c["reason"], "reason strings match 8.1 character for character"
    m = row.metrics
    assert m["video_id"] == w.cand_id
    assert m["views"] == c["cand"]["views"]
    assert m["age_h"] == pytest.approx(c["age"])
    assert m["vph"] == pytest.approx(c["vph"])
    assert m["ratio"] == pytest.approx(c["ratio"])
    assert m["baseline_n"] == c["n"]
    assert m["baseline_vph"] == pytest.approx(10.0 if c["n"] == 7 else (100.0 if c["n"] == 5 else 2.0))
    assert m["momentum"] is None and m["recent_vph"] is None
    parts = m["score_parts"]
    assert parts["vel"] == pytest.approx(c["vel"], abs=1e-4)
    assert parts["recency_w"] == pytest.approx(c["recency"], abs=1e-9)
    assert parts["length_w"] == pytest.approx(c["length"])
    assert parts["rising_w"] == c["rising"] and parts["conf_w"] == c["conf"]
    assert m["requires_join"] is False
    assert m["origin_entry"] == w.url
    assert m["duration_s"] == c["cand"].get("dur", 1800)
    assert parse_ts(m["observed_at"]) == NOW
    assert parse_ts(m["upload_ts"]) == NOW - hours(c["age"])
    assert row.kind == "source" and row.status == "new" and not row.stale
    assert row.platform == "youtube"
    assert row.source_url == w.cand_url
    assert row.id == sid("cr-1", "source", w.cand_url)
    assert row.channel_id == w.channel["id"] and row.channel_name == w.channel["name"]
    assert row.thumbnail
    assert list(row.moments) == []
    no_dash(row.reason, row.title, json.dumps(m))
    assert res.status in ("ok", "partial")


def test_case_d_rising_from_a_snapshot_12_hours_earlier(renv_factory):
    env, fx, w = case_env(renv_factory, "d", dict(age_h=48, views=3360))
    env.conn.execute("INSERT INTO research_snapshots(url, observed_at, views) VALUES (?,?,?)",
                     (w.cand_url, iso(NOW - hours(12)), 1200))
    env.conn.commit()
    env.run(fx)
    row = row_of(env, w)
    assert row.score == 37.5
    assert row.metrics["recent_vph"] == pytest.approx(180.0)
    assert row.metrics["momentum"] == pytest.approx(2.571, abs=1e-3)
    assert row.metrics["score_parts"]["rising_w"] == 1.25
    assert row.reason.startswith(A_REASON + " Rising now: 180")
    assert row.reason.endswith("views an hour over the last 12 hours.")


def test_case_d2_weak_momentum_gives_no_bonus(renv_factory):
    env, fx, w = case_env(renv_factory, "d2", dict(age_h=48, views=3360))
    env.conn.execute("INSERT INTO research_snapshots(url, observed_at, views) VALUES (?,?,?)",
                     (w.cand_url, iso(NOW - hours(12)), 2400))
    env.conn.commit()
    env.run(fx)
    row = row_of(env, w)
    assert row.score == 30.0
    assert row.metrics["momentum"] == pytest.approx(1.143, abs=1e-3)
    assert row.metrics["score_parts"]["rising_w"] == 1.0
    assert row.reason == A_REASON, "no Rising now clause below momentum 1.5"


@pytest.mark.parametrize("age_ago", [5, 73])
def test_ac4_snapshots_outside_6_to_72_hours_are_ignored(renv_factory, age_ago):
    env, fx, w = case_env(renv_factory, "d3", dict(age_h=48, views=3360))
    env.conn.execute("INSERT INTO research_snapshots(url, observed_at, views) VALUES (?,?,?)",
                     (w.cand_url, iso(NOW - hours(age_ago)), 100))
    env.conn.commit()
    env.run(fx)
    row = row_of(env, w)
    assert row.metrics["momentum"] is None and row.metrics["score_parts"]["rising_w"] == 1.0
    assert row.score == 30.0


def test_momentum_between_two_runs_uses_the_snapshot_the_first_run_stored(renv_factory):
    """Views grow from 3,360 to 5,520 in 12 hours: recent pace 180 an hour against a lifetime pace of 92."""
    env = renv_factory()
    fx = FakeExtractor(env.vt, now_fn=lambda: env.clock.now())
    ch = make_channel("grower")
    infos = []
    for n, r in enumerate((4, 6, 8, 10, 10, 12, 14)):
        info = make_info(f"grower_base{n}", ch, age_h=100, views=1000, dur=1800, title=f"Episode {n}: the grower archive")
        info["view_count"] = (lambda rate, t0: lambda f, now: int(rate * (now.timestamp() - t0) / 3600))(r, info["timestamp"])
        infos.append(info)
    cand = make_info("grower_cand", ch, age_h=48, views=3360, dur=1800, title="The grower breakout")
    cand["view_count"] = lambda f, now: 3360 if now <= NOW else 5520
    infos.append(cand)
    fx.add_channel(ch, videos=infos)
    env.add_campaign("cr-1", urls=[f"https://www.youtube.com/{ch['handle']}"])
    env.run(fx, now=NOW)
    url = watch_url(cand["id"])
    snaps = env.rows("SELECT observed_at, views FROM research_snapshots WHERE url=?", (url,))
    assert [(parse_ts(r["observed_at"]), r["views"]) for r in snaps] == [(NOW, 3360)]
    env.run(fx, now=NOW + hours(12), refresh=True)
    row = env.suggestions("cr-1", kind="source")[url]
    assert row.metrics["views"] == 5520
    assert row.metrics["age_h"] == pytest.approx(60.0)
    assert row.metrics["vph"] == pytest.approx(92.0)
    assert row.metrics["baseline_vph"] == pytest.approx(10.0)
    assert row.metrics["ratio"] == pytest.approx(9.2)
    assert row.metrics["recent_vph"] == pytest.approx(180.0)
    assert row.metrics["momentum"] == pytest.approx(180 / 92, abs=1e-3)
    assert row.metrics["score_parts"]["rising_w"] == 1.25
    assert row.score == 41.88


# ---------------------------------------------------------------------------------------------------------------
# thresholds seen through a run: G, H, I, J
# ---------------------------------------------------------------------------------------------------------------
def test_case_g_ratio_1_49_is_not_suggested_and_f_is(renv_factory):
    env = renv_factory()
    fx = FakeExtractor(env.vt)
    f = add_case_channel(fx, "f", dict(age_h=24, views=3600), rates=(100,) * 5)
    g = add_case_channel(fx, "g", dict(age_h=24, views=3576), rates=(100,) * 5)
    env.add_campaign("cr-1", urls=[f.url, g.url])
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert f.cand_url in rows and rows[f.cand_url].score == 13.22
    assert g.cand_url not in rows
    assert env.stats(res)["dropped"]["below_min_ratio"] >= 1


def test_case_h_999_views_is_below_min_views_even_with_a_huge_ratio(renv_factory):
    env, fx, w = case_env(renv_factory, "h", dict(age_h=1.5, views=999), rates=(100,) * 5)
    res = env.run(fx)
    assert row_of(env, w) is None
    assert env.stats(res)["dropped"]["below_min_views"] == 1


def test_views_of_exactly_1000_are_accepted(renv_factory):
    env, fx, w = case_env(renv_factory, "k1000", dict(age_h=24, views=1000), rates=(2,) * 6)
    env.run(fx)
    row = row_of(env, w)
    assert row is not None and row.metrics["views"] == 1000


def test_case_i_age_below_two_hours_is_floored(renv_factory):
    env, fx, w = case_env(renv_factory, "i", dict(age_h=0.5, views=5000))
    env.run(fx)
    row = row_of(env, w)
    assert row.metrics["age_h"] == 2.0
    assert row.metrics["vph"] == pytest.approx(2500.0)
    assert row.score == 79.72
    assert row.reason.startswith("2500 views an hour, 250.0x this channel's usual pace, posted ")


def test_e13_a_video_uploaded_in_the_future_is_treated_like_age_two_hours(renv_factory):
    env, fx, w = case_env(renv_factory, "fut", dict(age_h=-3.0, views=5000))
    env.run(fx)
    row = row_of(env, w)
    assert row is not None
    assert row.metrics["age_h"] == 2.0 and row.score == 79.72


def test_case_j_299_seconds_is_too_short_and_300_is_scored(renv_factory):
    env = renv_factory()
    fx = FakeExtractor(env.vt)
    short = add_case_channel(fx, "j299", dict(age_h=48, views=3360, dur=299))
    ok = add_case_channel(fx, "j300", dict(age_h=48, views=3360, dur=300))
    env.add_campaign("cr-1", urls=[short.url, ok.url])
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert short.cand_url not in rows
    assert rows[ok.cand_url].score == 24.0
    assert env.stats(res)["dropped"]["too_short"] == 1


# ---------------------------------------------------------------------------------------------------------------
# the 26 video channel: drops, moments, ties
# ---------------------------------------------------------------------------------------------------------------
TOUR = {**BIG_BUDGET, "detail_top_k": 30}


@pytest.fixture
def tour_run(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    res = env.run(fx)
    return env, fx, doc, res


def url_of(doc, key):
    return watch_url(doc["ids"][key])


def test_tour_channel_suggests_exactly_the_three_fast_videos(tour_run):
    env, fx, doc, res = tour_run
    rows = env.suggestions("cr-1", kind="source")
    assert set(rows) == {url_of(doc, "a1"), url_of(doc, "a3"), url_of(doc, "vod")}
    assert rows[url_of(doc, "a1")].score == 35.25  # 30.0 velocity + 5.25 heatmap_peak_bonus (2 peaks, max 0.9)
    assert rows[url_of(doc, "vod")].score == 30.0
    assert rows[url_of(doc, "a3")].score == 24.0
    for r in rows.values():
        assert r.metrics["baseline_n"] == 12 and r.metrics["baseline_vph"] == pytest.approx(10.0)


def test_tour_channel_drop_counters(tour_run):
    env, fx, doc, res = tour_run
    d = env.stats(res)["dropped"]
    assert d["private"] == 3, "[Private video], [Deleted video] and a members-only video"
    assert d["live"] == 2, "one live stream, one upcoming premiere"
    assert d["too_short"] == 1
    assert d["language_gate"] == 1
    assert d["age_restricted"] == 1
    assert d["outside_allowed"] == 1, "a collab video listed on the channel but owned by another channel"
    assert d["below_min_views"] == 1
    assert d["below_min_ratio"] == 13, "twelve ordinary back catalogue videos and one slow new one"


def test_stubs_dropped_by_the_cheap_filters_are_never_detail_read(tour_run):
    env, fx, doc, res = tour_run
    ids = doc["ids"]
    read = set(fx.detail_video_ids())
    for key in ("priv1", "priv2", "members", "short200", "live", "upcoming"):
        assert ids[key] not in read, f"{key} is dropped before the detail read (6.3 step 2)"
    for key in ("a1", "a3", "vod", "es", "adult", "collab"):
        assert ids[key] in read


def test_private_and_deleted_videos_never_raise_and_the_scan_continues(tour_run):
    env, fx, doc, res = tour_run
    assert res.status in ("ok", "partial")
    assert env.suggestions("cr-1", kind="source")


def test_e32_no_heatmap_and_fewer_than_three_chapters_means_empty_moments(tour_run):
    env, fx, doc, res = tour_run
    r = env.suggestions("cr-1", kind="source")[url_of(doc, "a3")]
    assert list(r.moments) == []
    assert r.reason == A_REASON


def test_heatmap_moments_and_the_replay_peak_clause(tour_run):
    env, fx, doc, res = tour_run
    r = env.suggestions("cr-1", kind="source")[url_of(doc, "a1")]
    assert [moment_tuple(m) for m in r.moments] == [(715, 797, 0.9, "heatmap"), (1795, 1841, 0.65, "heatmap")]
    assert r.reason == A_REASON + " Replay peaks at 11:55."


def test_chapter_moments_of_a_stream_replay(tour_run):
    env, fx, doc, res = tour_run
    r = env.suggestions("cr-1", kind="source")[url_of(doc, "vod")]
    assert [moment_tuple(m) for m in r.moments] == [(0, 90, 0.4, "chapter"), (3000, 3090, 0.4, "chapter"),
                                                    (5280, 5370, 0.4, "chapter")]
    assert r.reason == A_REASON, "chapter moments do not add a Replay peaks clause"


def test_the_streams_tab_is_scanned_for_past_livestreams(tour_run):
    env, fx, doc, res = tour_run
    tabs = fx.targets("flat")
    assert any(t.rstrip("/").endswith("/streams") for t in tabs)
    assert url_of(doc, "vod") in env.suggestions("cr-1", kind="source")


def test_moments_are_whole_seconds_inside_the_video_and_never_overlap(tour_run):
    env, fx, doc, res = tour_run
    for r in env.suggestions("cr-1", kind="source").values():
        ms = list(r.moments)
        assert len(ms) <= 5
        dur = r.metrics["duration_s"]
        spans = sorted((attr(m, "start_s"), attr(m, "end_s")) for m in ms)
        for a, b in spans:
            assert isinstance(a, int) and isinstance(b, int) and 0 <= a < b <= dur
        assert all(spans[i][1] <= spans[i + 1][0] for i in range(len(spans) - 1))


def test_equal_scores_are_broken_by_higher_views_first(renv_factory):
    """Without heatmap bonus, A1 (3,360 views) and the stream replay (3,780 views) both score 30.00: keeping one keeps the replay."""
    env = renv_factory(research={**TOUR, "per_campaign_sources": 1})
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    fx.videos[doc["ids"]["a1"]]["heatmap"] = []
    env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx)
    assert set(env.suggestions("cr-1", kind="source")) == {url_of(doc, "vod")}


def test_per_campaign_sources_keeps_the_top_n_by_score(renv_factory):
    env = renv_factory(research={**TOUR, "per_campaign_sources": 2})
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx)
    assert set(env.suggestions("cr-1", kind="source")) == {url_of(doc, "vod"), url_of(doc, "a1")}


def test_a_flat_scan_with_no_dates_durations_or_counts_gives_the_same_suggestions(renv_factory):
    """6.3 step 1: flat mode may omit any field, code must tolerate that. The detail read supplies the truth."""
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    fx.flat_style = "minimal"
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert set(rows) == {url_of(doc, "a1"), url_of(doc, "a3"), url_of(doc, "vod")}
    assert rows[url_of(doc, "a1")].score == 35.25 and rows[url_of(doc, "a3")].score == 24.0
    assert res.status in ("ok", "partial")


def test_detail_top_k_reads_the_newest_stubs_plus_outliers_by_flat_views(renv_factory):
    """Default detail_top_k is 12. A stub beyond them is read only when its flat views are at least twice the scan median."""
    env = renv_factory(research=BIG_BUDGET)
    fx = FakeExtractor(env.vt)
    ch = make_channel("topk")
    infos = [make_info(f"topk{n}", ch, age_h=100 + 30 * n, views=1000 + 10 * n, title=f"Episode {n}: topk") for n in range(16)]
    infos[14]["view_count"] = 9000          # an old video that took off: at least twice the median of the scan
    fx.add_channel(ch, videos=infos)
    env.add_campaign("cr-1", urls=[f"https://www.youtube.com/{ch['handle']}"])
    env.run(fx)
    read = set(fx.detail_video_ids())
    video_ids = [i["id"] for i in infos]
    assert set(video_ids[:12]) <= read
    assert video_ids[14] in read
    assert video_ids[12] not in read and video_ids[13] not in read and video_ids[15] not in read


# ---------------------------------------------------------------------------------------------------------------
# AC-9: availability, language, age, live
# ---------------------------------------------------------------------------------------------------------------
def candidate_world(renv_factory, extra_cands, research=None):
    """A baseline channel (7 videos) plus extra fast candidates with their own ids and overrides."""
    env = renv_factory(research=research)
    fx = FakeExtractor(env.vt)
    fx.flat_style = "minimal"
    ch = make_channel("gates")
    infos = [make_info(f"gates_base{n}", ch, age_h=100, views=int(r * 100), title=f"Episode {n}: gates archive")
             for n, r in enumerate((4, 6, 8, 10, 10, 12, 14))]
    cands = {}
    for key, over in extra_cands.items():
        over = dict(over)
        title = over.pop("title", f"Gate test {key}")
        info = make_info(f"gates_{key}", ch, age_h=48, views=3360, dur=1800, title=title, **over)
        cands[key] = info
        infos.append(info)
    infos.sort(key=lambda i: -(i["timestamp"] or 0))
    fx.add_channel(ch, videos=infos)
    env.add_campaign("cr-1", urls=[f"https://www.youtube.com/{ch['handle']}"])
    return env, fx, cands


@pytest.mark.parametrize("availability", ["private", "needs_auth", "premium_only", "subscriber_only", "unlisted"])
def test_ac9_non_public_availability_is_dropped_as_private(renv_factory, availability):
    env, fx, cands = candidate_world(renv_factory, {"x": dict(availability=availability), "ok": {}})
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert watch_url(cands["x"]["id"]) not in rows
    assert watch_url(cands["ok"]["id"]) in rows
    assert env.stats(res)["dropped"]["private"] == 1


def test_ac9_a_video_that_turns_private_at_the_detail_read_is_counted_not_raised(renv_factory):
    env, fx, cands = candidate_world(renv_factory, {"x": {}, "ok": {}})
    fx.private_ids.add(cands["x"]["id"])
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert watch_url(cands["x"]["id"]) not in rows and watch_url(cands["ok"]["id"]) in rows
    assert env.stats(res)["dropped"]["private"] == 1


@pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
def test_ac9_live_and_upcoming_are_dropped_at_any_stage(renv_factory, live_status):
    env, fx, cands = candidate_world(renv_factory, {"x": dict(live_status=live_status), "ok": {}})
    res = env.run(fx)
    assert watch_url(cands["x"]["id"]) not in env.suggestions("cr-1", kind="source")
    assert env.stats(res)["dropped"]["live"] == 1


def test_ac9_a_finished_livestream_is_a_normal_candidate(renv_factory):
    env, fx, cands = candidate_world(renv_factory, {"x": dict(live_status="was_live")})
    env.run(fx)
    assert watch_url(cands["x"]["id"]) in env.suggestions("cr-1", kind="source")


@pytest.mark.parametrize("limit,kept", [(17, True), (18, False), (21, False), (0, True), (None, True)])
def test_ac9_age_restriction_is_18_or_over(renv_factory, limit, kept):
    env, fx, cands = candidate_world(renv_factory, {"x": dict(age_limit=limit)})
    res = env.run(fx)
    assert (watch_url(cands["x"]["id"]) in env.suggestions("cr-1", kind="source")) is kept
    if not kept:
        assert env.stats(res)["dropped"]["age_restricted"] == 1


def test_ac9_language_gate_by_the_language_field(renv_factory):
    env, fx, cands = candidate_world(renv_factory, {"es": dict(language="es"), "gb": dict(language="en-GB"),
                                                    "us": dict(language="en-US"), "en": dict(language="en")})
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert watch_url(cands["es"]["id"]) not in rows
    for k in ("gb", "us", "en"):
        assert watch_url(cands[k]["id"]) in rows, k
    assert env.stats(res)["dropped"]["language_gate"] == 1


def test_ac9_missing_language_falls_back_to_the_scout_text_detector(renv_factory):
    from autoclip.scout.scoring import detect_language

    spanish = ("En este episodio hablamos de como hacer crecer un podcast y por que la constancia es la clave para el exito "
               "de los creadores que quieren vivir de su trabajo")
    assert detect_language("Como crecer con un podcast " + spanish) is not None, "fixture text must trip the scout detector"
    english = ("In this episode we talk about how to grow a podcast and why consistency is the key to success for creators "
               "who want to live off their work")
    assert detect_language("How to grow a podcast " + english) is None
    env, fx, cands = candidate_world(renv_factory, {
        "es": dict(language=None, title="Como crecer con un podcast", description=spanish),
        "en": dict(language=None, title="How to grow a podcast", description=english)})
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert watch_url(cands["es"]["id"]) not in rows
    assert watch_url(cands["en"]["id"]) in rows
    assert env.stats(res)["dropped"]["language_gate"] == 1


def test_e12_missing_views_and_missing_upload_time_are_dropped_not_guessed(renv_factory):
    env, fx, cands = candidate_world(renv_factory, {
        "nv": dict(view_count=None), "nt": dict(timestamp=None, upload_date=None), "ok": {}})
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert watch_url(cands["nv"]["id"]) not in rows and watch_url(cands["nt"]["id"]) not in rows
    assert watch_url(cands["ok"]["id"]) in rows
    d = env.stats(res)["dropped"]
    assert d["no_views"] == 1 and d["no_upload_time"] == 1


def test_seen_videos_are_not_rescored(renv_factory):
    env, fx, cands = candidate_world(renv_factory, {"used": {}, "dis": {}, "ok": {}})
    for key, status in (("used", "used"), ("dis", "dismissed")):
        insert_suggestion(env.conn, "cr-1", "source", watch_url(cands[key]["id"]), status=status, score=1.0)
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert rows[watch_url(cands["used"]["id"])].status == "used" and rows[watch_url(cands["used"]["id"])].score == 1.0
    assert rows[watch_url(cands["dis"]["id"])].status == "dismissed"
    assert env.stats(res)["dropped"]["seen"] == 2


# ---------------------------------------------------------------------------------------------------------------
# E14, E15, E16, E18: identity and upserts
# ---------------------------------------------------------------------------------------------------------------
def test_e14_same_video_via_channel_and_playlist_is_one_row(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    fx.add_playlist("PLx9tNq2LrV4kPw8", [doc["ids"]["a1"], doc["ids"]["a3"]])
    env.add_campaign("cr-1", urls=[TOUR_URL, "https://www.youtube.com/playlist?list=PLx9tNq2LrV4kPw8"])
    env.run(fx)
    n = env.rows("SELECT COUNT(*) n FROM research_suggestions WHERE campaign_id='cr-1' AND source_url=?", (url_of(doc, "a1"),))
    assert n[0]["n"] == 1


def test_e15_same_video_for_two_campaigns_is_one_row_per_campaign(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL], score=60.0)
    env.add_campaign("cr-2", title="Clip the Tour Podcast again", urls=[TOUR_URL], score=40.0)
    env.run(fx)
    a, b = env.suggestions("cr-1", kind="source"), env.suggestions("cr-2", kind="source")
    u = url_of(doc, "a1")
    assert u in a and u in b
    assert a[u].id != b[u].id
    assert a[u].id == sid("cr-1", "source", u) and b[u].id == sid("cr-2", "source", u)


def test_e16_identical_rerun_keeps_ids_scores_created_at_and_status(renv_factory):
    from autoclip import research

    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx, now=NOW)
    first = env.suggestions("cr-1", kind="source")
    research.set_status(env.conn, first[url_of(doc, "a3")].id, "dismissed")
    research.set_status(env.conn, first[url_of(doc, "a1")].id, "queued")
    later = NOW + hours(1)
    res = env.run(fx, now=later)
    second = env.suggestions("cr-1", kind="source")
    assert set(second) == set(first)
    for u, r in second.items():
        assert r.id == first[u].id and r.score == first[u].score and r.reason == first[u].reason
        assert parse_ts(r.created_at) == NOW, "created_at is set once"
    assert second[url_of(doc, "a3")].status == "dismissed", "a dismissed row stays dismissed"
    assert second[url_of(doc, "a1")].status == "queued", "a queued row is never reset to new"
    assert parse_ts(second[url_of(doc, "a1")].updated_at) == later
    assert parse_ts(second[url_of(doc, "vod")].updated_at) == later
    assert res.new == 0


def test_first_run_reports_new_rows_and_a_research_runs_row(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    res = env.run(fx)
    n_rows = env.rows("SELECT COUNT(*) n FROM research_suggestions")[0]["n"]
    assert res.new == n_rows and res.updated == 0 and res.expired == 0
    assert res.campaigns_considered == 1
    assert res.requests == fx.total > 0
    run = env.rows("SELECT * FROM research_runs WHERE id=?", (res.run_id,))[0]
    assert run["status"] == res.status and run["started_at"] and run["finished_at"]
    assert isinstance(json.loads(run["stats_json"]), dict)
    assert env.kv("last:research") is not None, "the stage records when it last ran (digest and loop read it)"
    assert all(s.run_id == res.run_id for s in res.suggestions)


def test_e18_a_suggestion_already_clipped_is_marked_used_and_never_new_again(renv_factory):
    from autoclip import db, research

    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    u = url_of(doc, "a1")
    sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    env.conn.execute("INSERT INTO source_origin(sha256, campaign_id, video_url, suggestion_id, created_at) VALUES (?,?,?,?,?)",
                     (sha, "cr-1", u, sid("cr-1", "source", u), iso(NOW)))
    db.kv_set(env.conn, f"clipped:{sha}", 4)
    env.run(fx)
    assert env.suggestions("cr-1", kind="source")[u].status == "used"
    env.run(fx, now=NOW + hours(1))
    assert env.suggestions("cr-1", kind="source")[u].status == "used", "used is terminal"
    assert u not in {s.source_url for s in research.list_suggestions(env.conn, campaign_id="cr-1")}


# ---------------------------------------------------------------------------------------------------------------
# E17 and expiry
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["done", "gated_status", "gated_factor", "ended"])
def test_e17_rows_of_a_campaign_that_stopped_being_eligible_become_expired(renv_factory, how):
    from autoclip import db, research

    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    camp = env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx, now=NOW)
    rows = env.suggestions("cr-1", kind="source")
    research.set_status(env.conn, rows[url_of(doc, "a1")].id, "queued")
    research.set_status(env.conn, rows[url_of(doc, "a3")].id, "dismissed")
    if how == "done":
        db.set_campaign_status(env.conn, "cr-1", "done")
    elif how == "gated_status":
        db.set_campaign_status(env.conn, "cr-1", "gated")
    elif how == "gated_factor":
        camp.score_factors = {"gated": True}
        db.save_campaign(env.conn, camp)
    else:
        camp.ends_at = "2026-11-30T00:00:00+00:00"
        db.save_campaign(env.conn, camp)
    fx.reset_calls()
    env.run(fx, now=NOW + hours(2))
    after = env.suggestions("cr-1", kind="source")
    assert after[url_of(doc, "a1")].status == "expired", "a queued row of a dead campaign expires"
    assert after[url_of(doc, "vod")].status == "expired"
    assert after[url_of(doc, "a3")].status == "dismissed", "dismissed rows are left alone"
    assert fx.total == 0, "no request for a campaign that is not eligible"


def test_expire_after_168_hours_unseen_and_found_again_returns_to_new(renv_factory):
    """One channel whose candidate keeps its pace of 70 views an hour as time passes, so it still qualifies when it returns."""
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    w = add_case_channel(fx, "refound", dict(age_h=48, views=3360))
    cand = fx.videos[w.cand_id]
    ts = cand["timestamp"]
    cand["view_count"] = lambda _fx, now: int(70 * (now.timestamp() - ts) / 3600)

    def at(when):
        fx.now_fn = lambda: when
        return when

    env.add_campaign("cr-1", urls=[w.url])
    env.run(fx, now=at(NOW))
    row = env.suggestions("cr-1", kind="source")[w.cand_url]
    assert row.status == "new"
    chan = fx.channels[f"@refound"]
    chan.videos_tab = [t for t in chan.videos_tab if t != w.cand_id]
    env.run(fx, now=at(NOW + hours(100)))
    assert env.suggestions("cr-1", kind="source")[w.cand_url].status == "new", "unseen for 100 h: still new"
    res = env.run(fx, now=at(NOW + hours(169)))
    assert env.suggestions("cr-1", kind="source")[w.cand_url].status == "expired", "unseen for more than 168 h"
    assert res.expired >= 1
    chan.videos_tab.insert(0, w.cand_id)
    env.run(fx, now=at(NOW + hours(173)))        # past the 3 h flat TTL of the +169 h read (6.8), so the tab is read again
    back = env.suggestions("cr-1", kind="source")[w.cand_url]
    assert back.status == "new", "expired goes back to new when a later run finds it again"
    assert back.id == row.id and parse_ts(back.created_at) == parse_ts(row.created_at)


def test_a_queued_row_is_left_alone_when_it_is_not_seen_for_a_long_time(renv_factory):
    from autoclip import research

    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    w = add_case_channel(fx, "stillqueued", dict(age_h=48, views=3360))
    env.add_campaign("cr-1", urls=[w.url])
    env.run(fx, now=NOW)
    rid = env.suggestions("cr-1", kind="source")[w.cand_url].id
    research.set_status(env.conn, rid, "queued")
    chan = fx.channels["@stillqueued"]
    chan.videos_tab = [t for t in chan.videos_tab if t != w.cand_id]
    env.run(fx, now=NOW + hours(200))
    assert env.suggestions("cr-1", kind="source")[w.cand_url].status == "queued"


def test_housekeeping_deletes_old_cache_snapshots_and_rows_and_keeps_50_runs(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    old, fresh = NOW - timedelta(days=15), NOW - timedelta(days=13)
    c = env.conn
    for key, when in (("old", old), ("fresh", fresh)):
        c.execute("INSERT INTO research_cache(key, kind, observed_at, ttl_s, payload_json) VALUES (?,?,?,?,?)",
                  (f"k-{key}", "detail", iso(when), 43200, "{}"))
        c.execute("INSERT INTO research_snapshots(url, observed_at, views) VALUES (?,?,?)",
                  (f"https://www.youtube.com/watch?v=snap{key}", iso(when), 10))
    insert_suggestion(c, "cr-1", "source", "https://www.youtube.com/watch?v=oldexpired", status="expired",
                      created=NOW - timedelta(days=40), updated=NOW - timedelta(days=31))
    insert_suggestion(c, "cr-1", "source", "https://www.youtube.com/watch?v=olddismiss", status="dismissed",
                      created=NOW - timedelta(days=40), updated=NOW - timedelta(days=31))
    insert_suggestion(c, "cr-1", "source", "https://www.youtube.com/watch?v=newdismiss", status="dismissed",
                      created=NOW - timedelta(days=20), updated=NOW - timedelta(days=10))
    for i in range(60):
        c.execute("INSERT INTO research_runs(id, started_at, finished_at, status) VALUES (?,?,?,?)",
                  (f"run{i:03d}", iso(NOW - timedelta(days=1, minutes=60 - i)), iso(NOW - timedelta(days=1)), "ok"))
    c.commit()
    env.run(fx)
    keys = {r["key"] for r in env.rows("SELECT key FROM research_cache")}
    assert "k-old" not in keys and "k-fresh" in keys
    snaps = {r["url"] for r in env.rows("SELECT url FROM research_snapshots")}
    assert "https://www.youtube.com/watch?v=snapold" not in snaps and "https://www.youtube.com/watch?v=snapfresh" in snaps
    urls = {r["source_url"] for r in env.rows("SELECT source_url FROM research_suggestions")}
    assert "https://www.youtube.com/watch?v=oldexpired" not in urls
    assert "https://www.youtube.com/watch?v=olddismiss" not in urls
    assert "https://www.youtube.com/watch?v=newdismiss" in urls
    runs = [r["id"] for r in env.rows("SELECT id FROM research_runs")]
    assert len(runs) <= 51 and "run000" not in runs and "run059" in runs


# ---------------------------------------------------------------------------------------------------------------
# snapshots (6.3 step 7) and the cache allow-list (5.2)
# ---------------------------------------------------------------------------------------------------------------
def test_snapshots_are_recorded_for_detailed_videos_and_deduplicated_within_30_minutes(renv_factory):
    env, fx, w = case_env(renv_factory, "snap", dict(age_h=48, views=3360))

    def snaps():
        return [(parse_ts(r["observed_at"]), r["views"]) for r in env.rows(
            "SELECT observed_at, views FROM research_snapshots WHERE url=? ORDER BY observed_at", (w.cand_url,))]

    env.run(fx, now=NOW)
    assert snaps() == [(NOW, 3360)]
    env.run(fx, now=NOW + timedelta(minutes=10), refresh=True)
    assert len(snaps()) == 1, "a second look within 30 minutes adds no snapshot"
    fx.videos[w.cand_id]["view_count"] = 3500
    env.run(fx, now=NOW + timedelta(minutes=70), refresh=True)
    assert snaps()[-1] == (NOW + timedelta(minutes=70), 3500)
    assert len(snaps()) == 2


def test_cache_payloads_hold_only_allow_listed_public_fields(renv_factory):
    env = renv_factory(research=TOUR)
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx)
    cache = env.rows("SELECT * FROM research_cache")
    assert cache, "responses are cached"
    assert {c["kind"] for c in cache} <= {"flat", "detail", "search", "channel"}
    ttl = {"flat": 10800, "detail": 43200, "search": 43200, "channel": 86400}
    seen_info = 0

    def walk(o):
        nonlocal seen_info
        if isinstance(o, dict):
            if "id" in o and ("title" in o or "webpage_url" in o):
                seen_info += 1
                assert set(o) <= ALLOW_LIST, f"fields outside the allow-list: {sorted(set(o) - ALLOW_LIST)}"
                if isinstance(o.get("description"), str):
                    assert len(o["description"]) <= 1000
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for c in cache:
        assert c["ttl_s"] == ttl[c["kind"]], c["kind"]
        for marker in SECRET_MARKERS:
            assert marker not in c["payload_json"]
        walk(json.loads(c["payload_json"]))
    assert seen_info > 10
    texts = json.dumps([json.loads(c["payload_json"]) for c in cache if c["kind"] == "detail"])
    assert "Dana Whitfield left a six figure law career" in texts, "the description is kept, only cut to 1000 chars"


# ---------------------------------------------------------------------------------------------------------------
# AC-15 for run output
# ---------------------------------------------------------------------------------------------------------------
def test_ac15_no_dash_in_anything_a_run_produces(tour_run):
    env, fx, doc, res = tour_run
    for r in env.suggestions("cr-1").values():
        no_dash(r.reason, r.title, r.channel_name, json.dumps(r.metrics), [attr(m, "note") for m in r.moments])
    no_dash(json.dumps(env.stats(res)), env.logs_text())
