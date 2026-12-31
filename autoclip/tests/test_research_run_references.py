"""research.run, kind reference: "proof" clips by small accounts (RESEARCH.md 6.7, 8.1; AC-1 R1 to R8, AC-3, E14, E21 to E26, E33).

The campaign allows the channel of The Tour Podcast (8,300 followers). Search results (fixture search_small_accounts.json)
are short clips by other accounts. References are looked at, never downloaded: the fakes have no download path at all.
"""
from __future__ import annotations

import json

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (NOW, TOUR_NAME, TOUR_URL, FakeExtractor, add_reference_world, add_tour_world, attr, load_fixture,
                         moment_tuple, no_dash, parse_ts, sid, watch_url)

BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500, "detail_top_k": 30, "per_campaign_refs": 20}
CLIP_QUERIES = {"the tour podcast clip", "the tour podcast highlights", "the tour podcast shorts"}


def setup(renv_factory, research=None, accounts=None, urls=None, with_sources=True):
    env = renv_factory(research={**BIG, **(research or {})}, accounts=accounts)
    fx = FakeExtractor(env.vt)
    tour = add_tour_world(fx)
    refs = add_reference_world(fx)
    env.add_campaign("cr-1", urls=urls if urls is not None else [TOUR_URL])
    return env, fx, tour, refs


@pytest.fixture
def ref_run(renv_factory):
    env, fx, tour, refs = setup(renv_factory)
    res = env.run(fx)
    return env, fx, tour, refs, res


def url_for(refs, key):
    return watch_url(refs["keys"][key])


def ref_rows(env):
    return env.suggestions("cr-1", kind="reference")


EXPECTED = {   # key: score (all from the worked examples R1 to R8, 6.7, plus the boundary cases of E25 and E26)
    "r1": 49.54, "r2": 63.40, "r4": 65.08, "r5": 24.77, "r7b": 49.54, "r8": 17.12, "e25a": 23.22, "e25b": 20.00, "e26": 25.85,
    "ovl": 41.43, "link": 40.87, "beyond": 40.00, "handle": 37.25,
}


def test_the_accepted_references_and_their_exact_scores(ref_run):
    env, fx, tour, refs, res = ref_run
    rows = ref_rows(env)
    assert set(rows) == {url_for(refs, k) for k in EXPECTED}
    for k, score in EXPECTED.items():
        assert rows[url_for(refs, k)].score == score, k


def test_r1_row_fields_and_metrics(ref_run):
    env, fx, tour, refs, res = ref_run
    r = ref_rows(env)[url_for(refs, "r1")]
    assert r.kind == "reference" and r.status == "new" and not r.stale
    assert r.id == sid("cr-1", "reference", url_for(refs, "r1"))
    assert r.platform == "youtube" and r.title == refs["videos"][refs["keys"]["r1"]]["title"]
    assert r.related_source_url is None
    m = r.metrics
    assert m["video_id"] == refs["keys"]["r1"]
    assert (m["views"], m["followers"]) == (60000, 2000)
    assert m["perf"] == pytest.approx(30.0)
    assert m["age_d"] == pytest.approx(10.0)
    assert m["duration_s"] == 40
    assert m["creator"] == TOUR_NAME
    assert m["match"] == "title"
    assert m["recency_w"] == pytest.approx(1.0)
    assert parse_ts(m["observed_at"]) == NOW


def test_recency_weights_of_older_references(ref_run):
    env, fx, tour, refs, res = ref_run
    rows = ref_rows(env)
    assert rows[url_for(refs, "r5")].metrics["recency_w"] == pytest.approx(0.5, abs=1e-6)
    assert rows[url_for(refs, "r8")].metrics["recency_w"] == pytest.approx(0.3455, abs=1e-4)


def test_ac6_reference_reason_strings_character_for_character(ref_run):
    env, fx, tour, refs, res = ref_run
    rows = ref_rows(env)
    assert rows[url_for(refs, "r1")].reason == (
        "A 2,000-follower account got 60,000 views on a short about The Tour Podcast, 30x its follower count. "
        "Study the hook and the moment, do not copy it.")
    assert rows[url_for(refs, "r2")].reason == (
        "A 50-follower account got 8,000 views on a short about The Tour Podcast, 80x its follower count. "
        "Study the hook and the moment, do not copy it.")
    no_dash(*[r.reason for r in rows.values()])


def test_r2_follower_floor_is_100_in_the_ratio_but_the_row_shows_the_real_count(ref_run):
    env, fx, tour, refs, res = ref_run
    r = ref_rows(env)[url_for(refs, "r2")]
    assert r.metrics["followers"] == 50 and r.metrics["perf"] == pytest.approx(80.0)


def test_rejections_are_counted_by_reason(ref_run):
    env, fx, tour, refs, res = ref_run
    d = env.stats(res)["dropped_ref"]
    assert d["low_perf"] == 2, "R3 (perf 2.5003) and the perf 2.99 boundary case"
    assert d.get("too_big", 0) == 0, "no <10k follower ceiling by default"
    assert d["low_views"] == 1, "R6, 4,999 views"
    assert d["too_long"] == 1, "R7, 91 seconds"
    assert d["too_old"] == 1, "age 61 days"
    assert d["followers_unknown"] == 1
    assert d["creators_own"] == 1, "the creator's own short found by the search"
    assert d["not_same_creator"] == 2, "an unrelated clip, and a title that only contains the name inside a longer word"
    assert d["language_gate"] == 1 and d["age_restricted"] == 1


@pytest.mark.parametrize("key", ["r3", "r6", "r7", "r8b", "e25c", "fu", "own_clip", "nsc1", "nsc2", "lang", "adult"])
def test_rejected_clips_have_no_row(ref_run, key):
    env, fx, tour, refs, res = ref_run
    assert url_for(refs, key) not in ref_rows(env)


def test_e25_and_e26_boundaries_inside_a_run(ref_run):
    env, fx, tour, refs, res = ref_run
    rows = ref_rows(env)
    assert url_for(refs, "e25a") in rows, "followers 9,999 is a small account"
    assert url_for(refs, "e25b") in rows, "perf exactly 3.0 passes"
    assert url_for(refs, "e26") in rows, "exactly 5,000 views passes"
    assert url_for(refs, "r7b") in rows, "exactly 90 seconds passes"
    assert url_for(refs, "r8") in rows, "exactly 60 days passes"


def test_same_clip_found_by_two_queries_is_one_row(ref_run):
    env, fx, tour, refs, res = ref_run
    n = env.rows("SELECT COUNT(*) n FROM research_suggestions WHERE kind='reference' AND source_url=?", (url_for(refs, "r1"),))
    assert n[0]["n"] == 1


def test_queries_are_the_three_creator_queries_lowercased_with_15_results_each(ref_run):
    env, fx, tour, refs, res = ref_run
    queries = set(fx.search_queries())
    assert CLIP_QUERIES <= queries
    assert len(fx.search_queries()) == 6, "3 creator queries + 3 video-title Shorts queries, deduplicated"
    assert {c.limit for c in fx.calls if c.method == "search"} == {15}


def test_with_budget_left_the_top_source_titles_become_quoted_queries(renv_factory):
    env, fx, tour, refs = setup(renv_factory, research={"ref_queries": 6})
    env.run(fx)
    queries = set(fx.search_queries())
    assert CLIP_QUERIES <= queries
    titles = {tour["details"][tour["ids"][k]]["title"].lower() for k in ("a1", "a3", "vod")}
    assert {q for q in queries if q not in CLIP_QUERIES} == {f'"{t}" shorts' for t in titles}


def test_ref_queries_caps_the_number_of_searches(renv_factory):
    env, fx, tour, refs = setup(renv_factory, research={"ref_queries": 1})
    env.run(fx)
    assert len(fx.search_queries()) == 1


# ---------------------------------------------------------------------------------------------------------------
# the same-creator rule and related_source_url
# ---------------------------------------------------------------------------------------------------------------
def test_title_overlap_with_an_allowed_source_ties_the_clip_to_that_source(ref_run):
    env, fx, tour, refs, res = ref_run
    r = ref_rows(env)[url_for(refs, "ovl")]
    assert r.metrics["match"] == "title_overlap"
    assert r.related_source_url == watch_url(tour["ids"]["a1"])


@pytest.mark.parametrize("key", ["link", "beyond"])
def test_a_description_link_to_an_allowed_source_ties_the_clip_to_it(ref_run, key):
    env, fx, tour, refs, res = ref_run
    r = ref_rows(env)[url_for(refs, key)]
    assert r.metrics["match"] == "description_link"
    assert r.related_source_url == watch_url(tour["ids"]["a1"])


def test_a_handle_in_the_title_is_the_same_creator(ref_run):
    env, fx, tour, refs, res = ref_run
    assert url_for(refs, "handle") in ref_rows(env)


def test_e21_reference_timestamp_becomes_a_moment_of_the_related_source(ref_run):
    from autoclip import research

    env, fx, tour, refs, res = ref_run
    a1 = env.suggestions("cr-1", kind="source")[watch_url(tour["ids"]["a1"])]
    assert [moment_tuple(m) for m in a1.moments] == [
        (715, 797, 0.9, "heatmap"), (1495, 1540, 0.9, "reference"), (1795, 1841, 0.65, "heatmap")]
    ref = [m for m in a1.moments if attr(m, "origin") == "reference"][0]
    assert attr(ref, "note") == "wild story from the road at 25:00"
    hints = research.moment_hints(env.conn, "cr-1", a1.source_url)
    assert {(h["start_s"], h["end_s"]) for h in hints} >= {(715, 797), (1495, 1540), (1795, 1841)}


def test_e33_a_timestamp_beyond_the_source_duration_is_ignored(ref_run):
    env, fx, tour, refs, res = ref_run
    a1 = env.suggestions("cr-1", kind="source")[watch_url(tour["ids"]["a1"])]
    assert all(attr(m, "end_s") <= 3600 for m in a1.moments)
    assert not any(attr(m, "start_s") >= 5000 for m in a1.moments)
    assert ref_rows(env)[url_for(refs, "beyond")].related_source_url == a1.source_url, "the clip is still a reference"


def test_default_per_campaign_refs_keeps_the_ten_best(renv_factory):
    env, fx, tour, refs = setup(renv_factory, research={"per_campaign_refs": 10})
    env.run(fx)
    rows = ref_rows(env)
    assert len(rows) == 10
    assert url_for(refs, "r8") not in rows and url_for(refs, "e25b") not in rows, "the two lowest scores drop out"
    assert url_for(refs, "r1") in rows and url_for(refs, "r7b") in rows


# ---------------------------------------------------------------------------------------------------------------
# E24, E2, creator identity
# ---------------------------------------------------------------------------------------------------------------
def test_e24_our_own_account_is_dropped_as_own_account(renv_factory):
    from autoclip import loop

    accounts = [{"id": "ig1", "platform": "instagram", "niche": "podcasts", "handle": "@clipsbymaya",
                 "created_at": "2026-11-01"}]
    env, fx, tour, refs = setup(renv_factory, accounts=accounts)
    order, _note = loop.report_order(env.conn, env.cfg, NOW)
    assert [c.id for _l, _r, c in order] == ["cr-1"], "the campaign must fit the account's lane for this test to mean anything"
    fx.set_search("the tour podcast shorts", refs["queries"]["the tour podcast shorts"] + [refs["keys"]["own_acct"]])
    fx.add_videos([refs["videos"][refs["keys"]["own_acct"]]])
    res = env.run(fx)
    assert url_for(refs, "own_acct") not in ref_rows(env)
    assert env.stats(res)["dropped_ref"]["own_account"] == 1


def test_e2_no_creator_identity_means_no_reference_search(renv_factory):
    env, fx, tour, refs = setup(renv_factory, urls=["https://drive.google.com/file/d/1AbC/view",
                                                    "https://cdn.example.com/media/ep1.mp4"])
    env.run(fx)
    assert fx.search_queries() == []
    assert env.suggestions("cr-1") == {}


def test_a_video_entry_gives_the_creator_identity_for_reference_search(renv_factory):
    a1_id = load_fixture("channel_tour_podcast")["ids"]["a1"]
    env, fx, tour, refs = setup(renv_factory, urls=[watch_url(a1_id)])
    env.run(fx)
    assert CLIP_QUERIES <= set(fx.search_queries())
    rows = ref_rows(env)
    assert url_for(refs, "r1") in rows, "the video's channel name is the creator name"
    sources = env.suggestions("cr-1", kind="source")
    assert set(sources) <= {watch_url(a1_id)}, "a video entry allows that video only"


def test_references_are_never_sources_and_sources_never_references(ref_run):
    env, fx, tour, refs, res = ref_run
    src, ref = set(env.suggestions("cr-1", kind="source")), set(ref_rows(env))
    assert not src & ref
    assert ref.isdisjoint({watch_url(tour["ids"][k]) for k in ("a1", "a3", "vod")})


def test_reference_urls_and_ids_are_canonical(ref_run):
    env, fx, tour, refs, res = ref_run
    for u, r in ref_rows(env).items():
        assert u.startswith("https://www.youtube.com/watch?v=") and "&" not in u
        assert r.id == sid("cr-1", "reference", u)


def test_nothing_in_a_reference_row_points_at_a_download(ref_run):
    env, fx, tour, refs, res = ref_run
    for r in ref_rows(env).values():
        blob = json.dumps(r.metrics) + r.reason + r.title
        assert "googlevideo" not in blob and ".mp4" not in blob
