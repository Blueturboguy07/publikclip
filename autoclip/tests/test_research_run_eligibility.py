"""Which campaigns research touches and what it may read for them (RESEARCH.md 6.1, 6.2; AC-7, AC-8, AC-10, E1 to E3, E5).

Each campaign points at its own fake channel, so "zero requests for this campaign" is checked from the fake's call log.
"""
from __future__ import annotations

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (HUB_URL, NOW, TOUR_URL, FakeExtractor, add_case_channel, add_tour_world, hours, load_fixture,
                         watch_url)

BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500, "detail_top_k": 30}
FAST = dict(age_h=48, views=3360)


def seeded(renv_factory, research=None, accounts=None):
    env = renv_factory(research={**BIG, **(research or {})}, accounts=accounts)
    fx = FakeExtractor(env.vt)
    return env, fx


def handle_of(url: str) -> str:
    return url.rsplit("/", 1)[-1].lower()


def requested(fx, url: str) -> bool:
    h = handle_of(url)
    return any(h in t.lower() for t in fx.targets("flat") + fx.targets("detail"))


# ---------------------------------------------------------------------------------------------------------------
# AC-8 and E1: eligibility
# ---------------------------------------------------------------------------------------------------------------
def test_ac8_campaigns_that_must_not_be_researched_make_no_request_and_get_no_rows(renv_factory):
    env, fx = seeded(renv_factory)
    ok = add_case_channel(fx, "okchan", FAST)
    gated = add_case_channel(fx, "gatedchan", FAST)
    ugc = add_case_channel(fx, "ugcchan", FAST)
    opaque_urls = ["https://drive.google.com/file/d/1AbC/view"]
    env.add_campaign("cr-ok", title="Clip the Tour Podcast", urls=[ok.url], score=80.0)
    env.add_campaign("cr-gated", title="Clip the Tour Podcast gated", urls=[gated.url], score=70.0,
                     score_factors={"gated": True, "reasons": ["geo"]})
    env.add_campaign("cr-ugc", title="UGC podcast reactions", urls=[ugc.url], score=60.0, kind="ugc")
    env.add_campaign("cr-none", title="Clip the Tour Podcast no sources", urls=[], score=55.0)
    env.add_campaign("cr-opaque", title="Clip the Tour Podcast drive", urls=opaque_urls, score=50.0)
    res = env.run(fx)
    assert not requested(fx, gated.url), "a gated campaign is never researched"
    assert not requested(fx, ugc.url), "a ugc campaign is never researched"
    assert requested(fx, ok.url)
    rows = env.suggestions()
    assert {r.campaign_id for r in rows.values()} == {"cr-ok"}
    assert ok.cand_url in env.suggestions("cr-ok", kind="source")
    assert res.skipped.get("campaign_gated", 0) >= 1
    assert res.skipped.get("not_eligible", 0) >= 1
    assert res.skipped.get("no_allowed_sources", 0) >= 1
    assert res.skipped.get("opaque_source", 0) >= 1


def test_ac8_a_campaign_with_no_usable_source_makes_zero_extractor_calls(renv_factory):
    env, fx = seeded(renv_factory)
    env.add_campaign("cr-none", urls=[], brief="Clip the best moments of The Tour Podcast on YouTube.", score=60.0)
    add_tour_world(fx)
    res = env.run(fx)
    assert fx.total == 0
    assert res.skipped.get("no_allowed_sources", 0) == 1
    assert env.suggestions() == {}


@pytest.mark.parametrize("how", ["status_gated", "status_done", "factor_gated", "ugc", "ended"])
def test_ac8_an_explicit_campaign_id_is_still_required_to_be_live_and_not_gated(renv_factory, how):
    env, fx = seeded(renv_factory)
    w = add_case_channel(fx, "explicit", FAST)
    over = {"status_gated": {"status": "gated"}, "status_done": {"status": "done"},
            "factor_gated": {"score_factors": {"gated": True}}, "ugc": {"kind": "ugc"},
            "ended": {"ends_at": "2026-11-20T00:00:00+00:00"}}[how]
    env.add_campaign("cr-x", title="Clip the Tour Podcast", urls=[w.url], score=50.0, **over)
    env.run(fx, campaign_ids=["cr-x"])
    assert fx.total == 0, f"{how}: no request for a campaign that must not be researched"
    assert env.suggestions() == {}


@pytest.mark.parametrize("how", ["status_gated", "status_done", "ended"])
def test_ac8_the_picker_never_lists_gated_done_or_ended_campaigns_so_research_never_reads_them(renv_factory, how):
    env, fx = seeded(renv_factory)
    w = add_case_channel(fx, "dead", FAST)
    over = {"status_gated": {"status": "gated"}, "status_done": {"status": "done"},
            "ended": {"ends_at": "2026-11-20T00:00:00+00:00"}}[how]
    env.add_campaign("cr-dead", title="Clip the Tour Podcast", urls=[w.url], score=90.0, **over)
    env.run(fx)
    assert fx.total == 0
    assert env.suggestions() == {}


def test_an_explicit_campaign_id_replaces_the_work_order(renv_factory):
    env, fx = seeded(renv_factory)
    a = add_case_channel(fx, "chana", FAST)
    b = add_case_channel(fx, "chanb", FAST)
    env.add_campaign("cr-a", title="Clip the Tour Podcast a", urls=[a.url], score=80.0)
    env.add_campaign("cr-b", title="Clip the Tour Podcast b", urls=[b.url], score=70.0)
    env.run(fx, campaign_ids=["cr-b"])
    assert requested(fx, b.url) and not requested(fx, a.url)
    assert {r.campaign_id for r in env.suggestions().values()} == {"cr-b"}


def test_the_work_order_filters_out_campaigns_that_fit_no_account_lane(renv_factory):
    from autoclip import loop

    accounts = [{"id": "yt1", "platform": "youtube", "niche": "gaming and esports", "created_at": "2026-11-01"}]
    env, fx = seeded(renv_factory, accounts=accounts)
    w = add_case_channel(fx, "podchan", FAST)
    env.add_campaign("cr-pod", title="Clip the Tour Podcast", urls=[w.url], score=80.0, platforms=["youtube"])
    assert loop.report_order(env.conn, env.cfg, NOW)[0] == [], "precondition: the picker would not work on this campaign"
    env.run(fx)
    assert fx.total == 0, "research follows the picker's own work order"
    env.run(fx, campaign_ids=["cr-pod"])
    assert fx.total > 0, "but an explicit campaign id replaces it"


def test_campaigns_are_visited_in_work_order_when_none_was_checked_before(renv_factory):
    env, fx = seeded(renv_factory)
    chans = [add_case_channel(fx, f"order{i}", FAST) for i in range(3)]
    for i, w in enumerate(chans):
        env.add_campaign(f"cr-{i}", title=f"Clip the Tour Podcast {i}", urls=[w.url], score=90.0 - 10 * i)
    env.run(fx)
    firsts = []
    for call in fx.calls:
        for i, w in enumerate(chans):
            if handle_of(w.url) in call.target.lower() and i not in firsts:
                firsts.append(i)
    assert firsts == [0, 1, 2]


def test_last_checked_is_recorded_and_makes_the_least_recently_checked_go_first(renv_factory):
    from autoclip import db

    env, fx = seeded(renv_factory)
    chans = [add_case_channel(fx, f"lc{i}", FAST) for i in range(3)]
    for i, w in enumerate(chans):
        env.add_campaign(f"cr-{i}", title=f"Clip the Tour Podcast {i}", urls=[w.url], score=90.0 - 10 * i)
    env.run(fx, now=NOW, limit=2)
    assert requested(fx, chans[0].url) and requested(fx, chans[1].url) and not requested(fx, chans[2].url)
    stamp = db.kv_time(env.conn, "research:last_checked:cr-0")
    assert stamp is not None and abs((stamp - NOW).total_seconds()) < 3600
    assert db.kv_get(env.conn, "research:last_checked:cr-2") is None
    fx.reset_calls()
    env.run(fx, now=NOW + hours(1), limit=2, refresh=True)
    assert requested(fx, chans[2].url), "never checked goes first"
    assert requested(fx, chans[0].url), "then the oldest check, work order breaks the tie"
    assert not requested(fx, chans[1].url)


def test_a_skipped_campaign_does_not_record_a_check(renv_factory):
    from autoclip import db

    env, fx = seeded(renv_factory)
    env.add_campaign("cr-none", urls=[], score=60.0)
    env.run(fx)
    assert db.kv_get(env.conn, "research:last_checked:cr-none") is None


# ---------------------------------------------------------------------------------------------------------------
# AC-7: the allowed channel is a hard boundary
# ---------------------------------------------------------------------------------------------------------------
def test_ac7_a_faster_unrelated_channel_never_gets_a_source_row(renv_factory):
    env, fx = seeded(renv_factory)
    doc = add_tour_world(fx)
    hub = load_fixture("channel_reaction_hub")
    env.add_campaign("cr-1", urls=[TOUR_URL])
    env.run(fx)
    hub_urls = {watch_url(v["id"]) for v in hub["videos_tab"]}
    rows = env.suggestions("cr-1", kind="source")
    assert rows and not set(rows) & hub_urls
    assert not any("reactionhubofficial" in t.lower() for t in fx.targets("flat")), "the other channel is never even scanned"


def test_ac7_a_video_entry_allows_only_that_video_not_its_channel(renv_factory):
    env, fx = seeded(renv_factory)
    doc = add_tour_world(fx)
    a1 = watch_url(doc["ids"]["a1"])
    env.add_campaign("cr-1", urls=[a1])
    env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert set(rows) <= {a1}, "the vod and the other fast videos of the same channel are not allowed"


def test_ac7_a_playlist_entry_allows_only_its_videos(renv_factory):
    env, fx = seeded(renv_factory)
    doc = add_tour_world(fx)
    fx.add_playlist("PLx9tNq2LrV4kPw8", [doc["ids"]["a1"], doc["ids"]["low"]])
    env.add_campaign("cr-1", urls=["https://www.youtube.com/playlist?list=PLx9tNq2LrV4kPw8"])
    env.run(fx)
    assert set(env.suggestions("cr-1", kind="source")) <= {watch_url(doc["ids"]["a1"])}, \
        "only the playlist's videos can become rows, not the rest of their channel"


def test_e5_a_deleted_channel_or_a_private_video_entry_is_counted_and_the_run_goes_on(renv_factory):
    env, fx = seeded(renv_factory)
    ok = add_case_channel(fx, "stillthere", FAST)
    gone = add_case_channel(fx, "wasdeleted", FAST)
    fx.channels[f"@wasdeleted"].state = "gone"
    priv_vid = add_case_channel(fx, "privvid", FAST)
    fx.private_ids.add(priv_vid.cand_id)
    env.add_campaign("cr-1", title="Clip the Tour Podcast", urls=[ok.url, gone.url, priv_vid.cand_url], score=80.0)
    res = env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert ok.cand_url in rows
    assert gone.cand_url not in rows and priv_vid.cand_url not in rows
    assert res.skipped.get("entry_unavailable", 0) == 2


# ---------------------------------------------------------------------------------------------------------------
# AC-10 and E3: brief derived sources
# ---------------------------------------------------------------------------------------------------------------
def test_ac10_brief_derived_sources_carry_requires_join_and_are_never_preferred(renv_factory):
    from autoclip import research

    env, fx = seeded(renv_factory)
    w = add_case_channel(fx, "briefchan", FAST)
    camp = env.add_campaign("cr-1", urls=[], brief=f"Clip only from {w.url} and credit the host.", score=70.0)
    env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    assert w.cand_url in rows
    assert rows[w.cand_url].metrics["requires_join"] is True
    assert all(r.metrics["requires_join"] is True for r in rows.values())
    assert research.preferred_urls(env.conn, "cr-1", limit=10) == []
    # after the join the marketplace shows the same URL in source_footage_urls: the rows stop being brief derived
    from autoclip import db

    camp.source_footage_urls = [w.url]
    db.save_campaign(env.conn, camp)
    env.run(fx, now=NOW + hours(1))
    rows = env.suggestions("cr-1", kind="source")
    assert rows[w.cand_url].metrics["requires_join"] is False
    assert "@briefchan" in rows[w.cand_url].metrics["origin_entry"].lower()
    assert research.preferred_urls(env.conn, "cr-1", limit=10) == [w.cand_url]


def test_e3_footage_urls_found_in_the_brief_only_once_the_campaign_lists_them(renv_factory):
    from autoclip import research

    env, fx = seeded(renv_factory)
    w = add_case_channel(fx, "listed", FAST)
    other = add_case_channel(fx, "mentioned", FAST)
    env.add_campaign("cr-1", urls=[w.url], brief=f"Background reading: {other.url}", score=70.0)
    env.run(fx)
    assert not requested(fx, other.url), "footage_urls win, the brief is not read when they exist"
    assert research.preferred_urls(env.conn, "cr-1", limit=10) == [w.cand_url]


def test_override_in_settings_beats_the_marketplace_footage(renv_factory):
    env = renv_factory(research={**BIG, "allowed_sources": {"cr-1": [HUB_URL]}})
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL], score=70.0)
    env.run(fx)
    rows = env.suggestions("cr-1", kind="source")
    hub = load_fixture("channel_reaction_hub")
    assert rows and set(rows) <= {watch_url(v["id"]) for v in hub["videos_tab"]}
    assert all("reactionhubofficial" in r.metrics["origin_entry"].lower() for r in rows.values())
    assert all(r.metrics["requires_join"] is False for r in rows.values()), "an override is authoritative"
