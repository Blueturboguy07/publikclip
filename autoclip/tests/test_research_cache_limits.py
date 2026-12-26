"""Cache, stale data, rate limits, cooldowns, budgets, the lock and the optional Data API.

RESEARCH.md 6.8, 6.10 and 11; AC-13, AC-17, AC-18, AC-19, AC-20; E6 to E11, E27 to E29, E31, E34, E35.

All time is fake: `now=` is injected and the request spacing runs on virtual time (researchkit.VirtualTime), so these tests
neither wait nor depend on the hour of the day. The fake yt-dlp counts every call per host and stamps it with virtual time.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (NOW, FakeApiClient, FakeExtractor, add_case_channel, attr, hours, install_ytdlp, iso, parse_ts)

FAST = dict(age_h=48, views=3360)           # worked example A: 70 views an hour against a baseline of 10, score 30.0
BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500}
SECRET = "TESTKEY123"


def one(renv_factory, *, research=None, cand=FAST, key="cachechan", settings=None, home_name="home"):
    env = renv_factory(research={**BIG, **(research or {})}, settings=settings, home_name=home_name)
    fx = FakeExtractor(env.vt)
    w = add_case_channel(fx, key, cand)
    env.add_campaign("cr-1", urls=[w.url], score=80.0)
    return env, fx, w


def many(renv_factory, n, *, research=None, cand=FAST, home_name="home"):
    env = renv_factory(research={**BIG, **(research or {})}, home_name=home_name)
    fx = FakeExtractor(env.vt)
    ws = []
    for i in range(n):
        w = add_case_channel(fx, f"bud{i}", cand)
        ws.append(w)
        env.add_campaign(f"cr-{i + 1}", title=f"Clip the Tour Podcast {i + 1}", urls=[w.url], score=90.0 - 10 * i)
    return env, fx, ws


def row(env, w, cid="cr-1"):
    return env.suggestions(cid, kind="source").get(w.cand_url)


def handle(w) -> str:
    return w.url.rsplit("/", 1)[-1].lower()


def touched(fx, w) -> bool:
    return any(handle(w) in t.lower() for t in fx.targets("flat"))


def cooldown_until(env, host="youtube.com"):
    from autoclip import db

    return db.kv_time(env.conn, f"research:cooldown_until:{host}")


def near(a, b, seconds=60):
    return a is not None and abs((a - b).total_seconds()) <= seconds


# ---------------------------------------------------------------------------------------------------------------
# AC-17: the cache
# ---------------------------------------------------------------------------------------------------------------
def test_ac17_a_second_run_inside_the_ttl_makes_no_request_and_changes_nothing_that_matters(renv_factory):
    env, fx, w = one(renv_factory)
    first = env.run(fx)
    assert first.requests == fx.total > 0, "the first run reads the channel from the network"
    assert first.cache_hits == 0
    before = row(env, w)
    assert before is not None and before.score == 30.0
    fx.reset_calls()
    second = env.run(fx, now=NOW + hours(1))
    assert fx.total == 0, "everything needed is fresh in the cache (flat 3 h, detail 12 h)"
    assert second.cache_hits > 0 and second.requests == 0
    after = row(env, w)
    assert (after.id, after.score, after.stale) == (before.id, 30.0, 0)
    assert after.metrics["age_h"] == 48.0, "age is measured at the time the data was observed, not now (E11)"
    assert env.stats(second)["cache_hits"] == second.cache_hits


def test_ac17_a_run_after_the_ttl_reads_again_and_the_new_numbers_replace_the_old_ones(renv_factory):
    """E8: cache older than its TTL and the refresh works: new data replaces it, stale stays 0."""
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.videos[w.cand_id]["view_count"] = 9000
    fx.reset_calls()
    res = env.run(fx, now=NOW + hours(40))
    assert fx.count(method="flat") > 0 and fx.count(method="detail") > 0
    r = row(env, w)
    assert r.metrics["views"] == 9000
    assert parse_ts(r.metrics["observed_at"]) == NOW + hours(40)
    assert r.stale == 0 and "(data" not in r.reason
    assert res.status in ("ok", "partial")


def test_ac17_just_past_the_flat_ttl_only_the_flat_scan_is_read_again(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.reset_calls()
    env.run(fx, now=NOW + timedelta(hours=3, minutes=1))
    assert fx.count(method="flat") >= 1, "flat entries live 3 hours"
    assert fx.count(method="detail") == 0, "detail entries live 12 hours"


def test_ac17_just_inside_the_flat_ttl_nothing_is_read_again(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.reset_calls()
    env.run(fx, now=NOW + timedelta(hours=2, minutes=59))
    assert fx.total == 0


def test_refresh_ignores_a_fresh_cache(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.reset_calls()
    res = env.run(fx, now=NOW + hours(1), refresh=True)
    assert fx.count(method="flat") >= 1 and fx.count(method="detail") >= 1
    assert res.cache_hits == 0


def test_e9_a_failed_refresh_uses_the_40_hour_old_entry_and_marks_the_row_stale(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.fail("network")
    fx.reset_calls()
    res = env.run(fx, now=NOW + hours(40))
    assert fx.total > 0, "the refresh was tried first"
    r = row(env, w)
    assert r is not None and r.stale == 1
    assert r.reason.endswith(" (data 40 hours old)")
    assert r.reason.startswith("70 views an hour, 7.0x this channel's usual pace, posted 2 days ago.")
    assert r.score == 30.0 and r.metrics["age_h"] == 48.0, "E11: age at the observation, so velocity is not diluted by the 40 hours"
    assert res.status in ("ok", "partial")


def test_e11_a_30_hour_old_entry_keeps_the_age_it_had_when_it_was_observed(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.fail("network")
    env.run(fx, now=NOW + hours(30))
    r = row(env, w)
    assert r.stale == 1 and r.reason.endswith(" (data 30 hours old)")
    assert r.metrics["age_h"] == 48.0 and r.metrics["vph"] == 70.0
    assert parse_ts(r.metrics["observed_at"]) == NOW


def test_e10_an_80_hour_old_entry_is_not_used_when_the_refresh_fails(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    first = row(env, w)
    fx.fail("network")
    env.run(fx, now=NOW + hours(80))
    after = row(env, w)
    assert parse_ts(after.updated_at) == parse_ts(first.updated_at) == NOW, "nothing was derived from the 80 hour old data"
    assert after.stale == 0 and "(data 80" not in after.reason
    assert not any(r.stale for r in env.suggestions().values())


def test_e10_the_72_hour_edge_is_inclusive_and_73_is_a_miss(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.fail("network")
    env.run(fx, now=NOW + hours(72))
    r = row(env, w)
    assert r.stale == 1 and r.reason.endswith(" (data 72 hours old)")
    env2, fx2, w2 = one(renv_factory, key="edgechan", home_name="home2")
    env2.run(fx2)
    fx2.fail("network")
    env2.run(fx2, now=NOW + hours(73))
    r2 = row(env2, w2)
    assert parse_ts(r2.updated_at) == NOW and r2.stale == 0


def test_a_later_successful_refresh_clears_the_stale_mark(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.fail("network")
    env.run(fx, now=NOW + hours(40))
    assert row(env, w).stale == 1
    fx.clear_failures()
    env.run(fx, now=NOW + hours(41))
    r = row(env, w)
    assert r.stale == 0 and "(data" not in r.reason


def test_offline_never_requests_and_uses_entries_up_to_72_hours(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.reset_calls()
    res = env.run(fx, now=NOW + hours(40), offline=True)
    assert fx.total == 0 and res.requests == 0
    r = row(env, w)
    assert r.stale == 1 and r.reason.endswith(" (data 40 hours old)")


def test_offline_inside_the_ttl_is_a_plain_cache_read(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    fx.reset_calls()
    env.run(fx, now=NOW + hours(1), offline=True)
    assert fx.total == 0
    assert row(env, w).stale == 0


def test_offline_with_an_80_hour_old_cache_derives_nothing_and_requests_nothing(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    first = row(env, w)
    fx.reset_calls()
    env.run(fx, now=NOW + hours(80), offline=True)
    assert fx.total == 0
    assert parse_ts(row(env, w).updated_at) == parse_ts(first.updated_at)


def test_offline_with_an_empty_cache_makes_no_request_and_no_rows(renv_factory):
    env, fx, w = one(renv_factory)
    res = env.run(fx, offline=True)
    assert fx.total == 0 and env.suggestions() == {}
    assert res.status in ("ok", "partial")


# ---------------------------------------------------------------------------------------------------------------
# AC-18 / E6 / E7: rate limits and the cooldown ladder
# ---------------------------------------------------------------------------------------------------------------
def three_campaigns_with_a_trip_on_the_second(renv_factory):
    env, fx, ws = many(renv_factory, 3)
    rule = fx.fail("rate_limited", contains=handle(ws[1]))
    return env, fx, ws, rule


def test_ac18_a_rate_limit_stops_every_further_youtube_call_in_the_run(renv_factory):
    env, fx, ws, rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    res = env.run(fx)
    assert rule.used == 1, "the tripped request is not repeated"
    assert fx.calls[-1].target.lower().count(handle(ws[1])) == 1, "nothing was requested after the tripped call"
    assert not touched(fx, ws[2]), "the third campaign is not read once youtube.com has tripped"
    assert res.status == "rate_limited"
    assert "youtube.com" in res.rate_limited_hosts
    assert env.stats(res)["rate_limited_hosts"] == ["youtube.com"]


def test_ac18_campaigns_finished_before_the_trip_are_saved(renv_factory):
    env, fx, ws, _rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    env.run(fx)
    assert row(env, ws[0], "cr-1") is not None, "the first campaign finished before the trip"
    assert env.suggestions("cr-2") == {} and env.suggestions("cr-3") == {}


def test_ac18_the_cooldown_is_two_hours_and_is_recorded_for_later_runs(renv_factory):
    env, fx, ws, _rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    res = env.run(fx)
    assert near(cooldown_until(env), NOW + hours(2))
    assert res.skipped.get("rate_limited", 0) >= 1


def test_ac18_a_run_inside_the_cooldown_makes_no_youtube_call(renv_factory):
    env, fx, ws, _rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    env.run(fx)
    fx.clear_failures()
    fx.reset_calls()
    res = env.run(fx, now=NOW + hours(1), refresh=True)
    assert fx.count(host="youtube.com") == 0, "even a forced refresh obeys the cooldown"
    assert res.skipped.get("rate_limited", 0) >= 1
    assert near(cooldown_until(env), NOW + hours(2)), "an untried host keeps its cooldown"


def test_ac18_inside_the_cooldown_saved_results_stay_and_cached_campaigns_still_work(renv_factory):
    env, fx, ws, _rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    env.run(fx)
    fx.clear_failures()
    fx.reset_calls()
    env.run(fx, now=NOW + hours(1))
    assert row(env, ws[0], "cr-1") is not None and row(env, ws[0], "cr-1").stale == 0
    assert fx.count(host="youtube.com") == 0


def test_ac18_the_second_trip_right_after_the_cooldown_sets_four_hours(renv_factory):
    env, fx, ws, _rule = three_campaigns_with_a_trip_on_the_second(renv_factory)
    env.run(fx)
    later = NOW + hours(2) + timedelta(minutes=1)
    fx.clear_failures()
    fx.fail("rate_limited", host="youtube.com")
    fx.reset_calls()
    res = env.run(fx, now=later, refresh=True)
    assert fx.count(host="youtube.com") >= 1, "the cooldown is over, so youtube is tried again"
    assert res.status == "rate_limited"
    assert near(cooldown_until(env), later + hours(4))


def test_e7_the_ladder_is_2_4_8_16_24_and_stays_at_24(renv_factory):
    env, fx, w = one(renv_factory)
    fx.fail("rate_limited", host="youtube.com")
    t = NOW
    for expected in (2, 4, 8, 16, 24, 24):
        fx.reset_calls()
        res = env.run(fx, now=t, refresh=True)
        assert res.status == "rate_limited", f"trip for the {expected} hour rung"
        assert near(cooldown_until(env), t + hours(expected)), f"rung {expected}"
        t = cooldown_until(env) + timedelta(minutes=1)


def test_e7_a_clean_run_after_the_cooldown_resets_the_ladder(renv_factory):
    env, fx, w = one(renv_factory)
    rule = fx.fail("rate_limited", host="youtube.com")
    env.run(fx, now=NOW, refresh=True)
    t1 = cooldown_until(env) + timedelta(minutes=1)
    env.run(fx, now=t1, refresh=True)
    assert near(cooldown_until(env), t1 + hours(4)), "two trips in a row: 4 hours"
    fx.rules.remove(rule)
    t2 = cooldown_until(env) + timedelta(minutes=1)
    res = env.run(fx, now=t2, refresh=True)
    assert res.status in ("ok", "partial") and row(env, w) is not None, "a clean run"
    fx.fail("rate_limited", host="youtube.com")
    t3 = t2 + hours(1)
    env.run(fx, now=t3, refresh=True)
    assert near(cooldown_until(env), t3 + hours(2)), "the ladder started again at the first rung"


def test_e6_a_cooldown_with_a_stale_cache_uses_the_cache_for_later_runs(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)                                   # fresh data at NOW
    fx.fail("rate_limited", host="youtube.com")
    res = env.run(fx, now=NOW + hours(5))         # flat entries are past their 3 hour TTL: refresh trips the host
    assert res.status == "rate_limited"
    r = row(env, w)
    assert r.stale == 1 and r.reason.endswith(" (data 5 hours old)")
    fx.clear_failures()
    fx.reset_calls()
    env.run(fx, now=NOW + hours(6))
    assert fx.count(host="youtube.com") == 0, "still inside the cooldown"
    r = row(env, w)
    assert r.stale == 1 and r.reason.endswith(" (data 6 hours old)")


def test_e6_a_cooldown_with_no_cache_skips_the_campaign_and_requests_nothing(renv_factory):
    env, fx, ws = many(renv_factory, 2)
    from autoclip import db

    db.kv_set(env.conn, "research:cooldown_until:youtube.com", iso(NOW + hours(2)))
    res = env.run(fx)
    assert fx.total == 0
    assert res.skipped.get("rate_limited", 0) == 2
    assert env.suggestions() == {}


def test_e6_a_cooldown_that_has_ended_lets_requests_through(renv_factory):
    env, fx, w = one(renv_factory)
    from autoclip import db

    db.kv_set(env.conn, "research:cooldown_until:youtube.com", iso(NOW - timedelta(minutes=1)))
    res = env.run(fx)
    assert fx.total > 0 and row(env, w) is not None and res.status == "ok"


@pytest.mark.parametrize("botcheck", [False, True], ids=["http_429", "confirm_you_are_not_a_bot"])
def test_a_429_and_a_bot_check_from_the_real_wrapper_both_trip_the_host(renv_factory, monkeypatch, botcheck):
    from autoclip import research

    env, fx, w = one(renv_factory)
    boundary = install_ytdlp(monkeypatch, fx)
    boundary.botcheck_text = botcheck
    fx.fail("rate_limited", host="youtube.com")
    env.clock.set(NOW)
    res = research.run(env.conn, env.cfg, now=NOW)
    assert res.status == "rate_limited" and "youtube.com" in res.rate_limited_hosts
    assert near(cooldown_until(env), NOW + hours(2))


def test_an_unavailable_video_from_the_real_wrapper_is_not_a_rate_limit(renv_factory, monkeypatch):
    from autoclip import research

    env, fx, w = one(renv_factory)
    install_ytdlp(monkeypatch, fx)
    fx.private_ids.add(w.cand_id)
    env.clock.set(NOW)
    res = research.run(env.conn, env.cfg, now=NOW)
    assert res.status in ("ok", "partial")
    assert cooldown_until(env) is None and res.rate_limited_hosts == []


def test_e6_the_cooldown_belongs_to_one_host_and_other_hosts_continue(renv_factory):
    """E35: a login wall on Instagram trips instagram.com only; the YouTube entry of the same campaign is still read."""
    env, fx, w = one(renv_factory)
    fx.fail("login_wall", host="instagram.com")
    from autoclip import db

    env.add_campaign("cr-1", urls=["https://www.instagram.com/tourpodcast.clips/", w.url,
                                          "https://www.instagram.com/tourpodcast.official/"], score=80.0)
    res = env.run(fx)
    assert fx.count(host="instagram.com") == 1, "the host is stopped for the rest of the run after the first wall"
    assert row(env, w) is not None, "YouTube was not affected"
    assert "instagram.com" in res.rate_limited_hosts and "youtube.com" not in res.rate_limited_hosts
    assert near(cooldown_until(env, "instagram.com"), NOW + hours(2))
    assert cooldown_until(env) is None
    stats = env.stats(res)
    counted = stats.get("dropped", {}).get("login_wall", 0) + res.skipped.get("login_wall", 0)
    assert counted >= 1, "the login wall is counted, not hidden"
    assert db.kv_get(env.conn, "last:research") is not None
    assert not any(r.platform == "instagram" for r in env.suggestions().values()), "no row from a wall"


def test_e35_tiktok_is_treated_the_same_way(renv_factory):
    env, fx, w = one(renv_factory)
    fx.fail("login_wall", host="tiktok.com")
    env.add_campaign("cr-1", urls=["https://www.tiktok.com/@tourpodcast", w.url], score=80.0)
    res = env.run(fx)
    assert "tiktok.com" in res.rate_limited_hosts and fx.count(host="tiktok.com") == 1
    assert near(cooldown_until(env, "tiktok.com"), NOW + hours(2))
    fx.clear_failures()
    fx.reset_calls()
    env.run(fx, now=NOW + hours(1), refresh=True)
    assert fx.count(host="tiktok.com") == 0, "inside the cooldown, no call to the host"


# ---------------------------------------------------------------------------------------------------------------
# AC-19 / E34: spacing and budgets
# ---------------------------------------------------------------------------------------------------------------
def test_ac19_two_calls_to_one_host_are_at_least_min_interval_apart(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    gaps = fx.gaps("youtube.com")
    assert len(gaps) >= 4, "the scan makes several requests"
    assert min(gaps) >= 3.0 - 1e-6, f"default min_interval_s is 3.0, saw {min(gaps)}"
    assert env.vt.total_slept >= 3.0 * (len(gaps) - 1) - 1e-6, "the spacing was kept by waiting, on the fake clock"


def test_ac19_the_interval_follows_the_setting(renv_factory):
    env, fx, w = one(renv_factory, research={"min_interval_s": 7.5})
    env.run(fx)
    gaps = fx.gaps("youtube.com")
    assert gaps and min(gaps) >= 7.5 - 1e-6


def test_ac19_youtu_be_and_youtube_com_are_one_host_for_spacing(renv_factory):
    env, fx, w = one(renv_factory)
    env.add_campaign("cr-1", urls=[f"https://youtu.be/{w.cand_id}", w.url], score=80.0)
    env.run(fx)
    assert fx.count(host="youtube.com") == fx.total
    assert min(fx.gaps("youtube.com")) >= 3.0 - 1e-6


def test_ac19_cache_hits_cost_no_waiting(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    slept = env.vt.total_slept
    env.run(fx, now=NOW + hours(1))
    assert env.vt.total_slept == slept


def one_campaign_cost(renv_factory):
    env, fx, ws = many(renv_factory, 1, home_name="measure")
    env.run(fx)
    assert fx.total > 3, "precondition: a channel costs several requests"
    return fx.total


def test_ac19_max_requests_per_run_is_never_exceeded_and_excess_campaigns_are_skipped(renv_factory):
    cost = one_campaign_cost(renv_factory)
    env, fx, ws = many(renv_factory, 3, research={"max_requests_per_run": cost})
    res = env.run(fx)
    assert fx.total <= cost and res.requests <= cost
    assert row(env, ws[0], "cr-1") is not None
    assert env.suggestions("cr-3") == {}
    assert res.skipped.get("request_budget", 0) >= 2
    assert res.status == "partial"


def test_ac19_a_tiny_budget_still_never_overruns(renv_factory):
    env, fx, ws = many(renv_factory, 2, research={"max_requests_per_run": 2})
    res = env.run(fx)
    assert fx.total <= 2 and res.requests <= 2
    assert res.skipped.get("request_budget", 0) >= 1


def test_ac19_per_campaign_requests_caps_one_campaign(renv_factory):
    env, fx, w = one(renv_factory, research={"per_campaign_requests": 2})
    res = env.run(fx)
    assert fx.total <= 2
    assert res.status in ("partial", "ok")


def test_e34_skipped_campaigns_go_first_in_the_next_run_and_all_get_served_in_the_end(renv_factory):
    cost = one_campaign_cost(renv_factory)
    env, fx, ws = many(renv_factory, 3, research={"max_requests_per_run": cost})
    env.run(fx)
    assert touched(fx, ws[0]) and not touched(fx, ws[1])
    fx.reset_calls()
    res2 = env.run(fx, now=NOW + hours(1), refresh=True)
    assert handle(ws[1]) in fx.targets("flat")[0].lower(), "the campaign skipped for budget goes first now"
    assert not touched(fx, ws[0]) and res2.skipped.get("request_budget", 0) >= 1
    fx.reset_calls()
    env.run(fx, now=NOW + hours(2), refresh=True)
    assert handle(ws[2]) in fx.targets("flat")[0].lower()
    for i, w in enumerate(ws):
        assert row(env, w, f"cr-{i + 1}") is not None, f"campaign {i + 1} was never starved"


def test_budget_exhaustion_is_not_a_rate_limit(renv_factory):
    env, fx, ws = many(renv_factory, 2, research={"max_requests_per_run": 3})
    res = env.run(fx)
    assert res.rate_limited_hosts == [] and cooldown_until(env) is None


# ---------------------------------------------------------------------------------------------------------------
# AC-20 / E29 / E31: lock and master switch
# ---------------------------------------------------------------------------------------------------------------
def research_state(env):
    tables = ("research_suggestions", "research_cache", "research_snapshots", "source_origin", "marketplace_connections")
    snap = {t: [tuple(r) for r in env.conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()] for t in tables}
    snap["kv"] = [tuple(r) for r in env.conn.execute("SELECT * FROM kv ORDER BY key").fetchall()]
    return snap


def test_ac20_a_run_while_the_lock_is_held_returns_busy_and_changes_nothing(renv_factory):
    from autoclip.post.browser import file_lock

    env, fx, w = one(renv_factory)
    env.seed_activity()
    before, protected = research_state(env), env.protected()
    with file_lock(env.home / "locks" / "research.lock", wait_seconds=0):
        res = env.run(fx)
    assert res.status == "busy"
    assert fx.total == 0
    assert research_state(env) == before
    assert env.protected() == protected
    ran = env.rows("SELECT status FROM research_runs")
    assert all(r["status"] == "busy" for r in ran), "at most a run row that says busy"
    ok = env.run(fx)
    assert ok.status == "ok" and row(env, w) is not None, "the lock is only held while the other run lives"


def test_ac20_a_run_started_while_another_is_in_the_middle_gets_busy(renv_factory):
    from autoclip import research

    env, fx, w = one(renv_factory)
    inner = {}
    other = FakeExtractor(env.vt)

    def poke(call):
        if "result" not in inner:
            inner["result"] = research.run(env.conn, env.cfg, now=NOW, extractor=other)

    fx.hook = poke
    res = env.run(fx)
    assert res.status == "ok" and row(env, w) is not None
    assert inner["result"].status == "busy"
    assert other.total == 0


def test_ac20_the_lock_is_released_after_a_run_even_one_that_failed(renv_factory):
    env, fx, w = one(renv_factory)
    env.run(fx)
    assert not (env.home / "locks" / "research.lock").exists()
    def boom(call):
        raise ValueError("the extractor blew up in a way nobody planned")

    fx.hook = boom
    try:
        env.run(fx, now=NOW + hours(50))
    except Exception:  # whether run() or its stage wrapper absorbs it is not part of this test
        pass
    assert not (env.home / "locks" / "research.lock").exists()
    fx.hook = None
    assert env.run(fx, now=NOW + hours(51)).status != "busy"


def test_e31_a_disabled_module_makes_no_request_and_writes_no_rows(renv_factory):
    env, fx, w = one(renv_factory, research={"enabled": False})
    res = env.run(fx)
    assert res.status == "disabled"
    assert fx.total == 0 and env.suggestions() == {}
    assert env.rows("SELECT COUNT(*) AS n FROM research_cache")[0]["n"] == 0


# ---------------------------------------------------------------------------------------------------------------
# AC-13 / E27 / E28: the optional Data API, secrets and fixed options
# ---------------------------------------------------------------------------------------------------------------
def every_byte_under(root):
    for p in root.rglob("*"):
        if p.is_file():
            try:
                yield p, p.read_bytes()
            except OSError:
                continue


def test_e27_ac13_a_failing_api_falls_back_to_ytdlp_and_the_key_is_nowhere(renv_factory, monkeypatch, caplog):
    import logging

    env, fx, w = one(renv_factory)
    monkeypatch.setenv("AUTOCLIP_YOUTUBE_API_KEY", SECRET)
    api = FakeApiClient(SECRET)
    with caplog.at_level(logging.DEBUG):
        res = env.run(fx, api_client=api)
    assert res.status in ("ok", "partial")
    assert api.accessed, "the key is set, so the API was tried"
    assert not any("search" in name.lower() for name in api.accessed + [c[0] for c in api.calls]), "search.list costs 100 units and is never used"
    assert row(env, w) is not None and row(env, w).score == 30.0, "yt-dlp carried the run"
    assert fx.total > 0
    assert SECRET not in caplog.text
    env.conn.commit()
    for path, blob in every_byte_under(env.home):
        assert SECRET.encode() not in blob, f"{path.name} holds the API key"
    logs = env.logs_text()
    assert SECRET not in logs
    for line in logs.splitlines():
        if "key=" in line:
            assert "key=***" in line and "key=" + SECRET not in line


def test_e28_a_key_inside_an_exception_text_is_masked_wherever_it_is_written(renv_factory, monkeypatch, caplog):
    import logging

    env, fx, w = one(renv_factory)
    monkeypatch.setenv("AUTOCLIP_YOUTUBE_API_KEY", SECRET)
    fx.fail("network", method="detail", message=f"HTTP 400: https://www.googleapis.com/youtube/v3/videos?id=x&key={SECRET}&part=snippet")
    with caplog.at_level(logging.DEBUG):
        env.run(fx, api_client=FakeApiClient(SECRET))
    env.conn.commit()
    assert SECRET not in caplog.text
    for path, blob in every_byte_under(env.home):
        assert SECRET.encode() not in blob, f"{path.name} holds the API key"
    runs = env.rows("SELECT stats_json FROM research_runs")
    assert runs and all(SECRET not in r["stats_json"] for r in runs)
    mentions = [ln for ln in (caplog.text + env.logs_text()).splitlines() if "googleapis.com" in ln]
    assert all("key=***" in ln for ln in mentions), "a logged URL shows key=***"


@pytest.mark.parametrize("how", ["setting_zero", "kv_spent"])
def test_the_daily_unit_ceiling_stops_api_use(renv_factory, monkeypatch, how):
    from autoclip import db

    env, fx, w = one(renv_factory, research={"api_daily_units": 0} if how == "setting_zero" else None)
    monkeypatch.setenv("AUTOCLIP_YOUTUBE_API_KEY", SECRET)
    if how == "kv_spent":
        db.kv_set(env.conn, "research:api_units:2026-12-01", 2000)
    api = FakeApiClient(SECRET)
    env.run(fx, api_client=api)
    assert api.calls == [] and api.accessed == [], "no unit left today"
    assert row(env, w) is not None


def test_ac13_the_default_extractor_builds_fixed_options_with_no_credentials(renv_factory, monkeypatch):
    from autoclip import research

    env, fx, w = one(renv_factory)
    boundary = install_ytdlp(monkeypatch, fx)
    monkeypatch.setenv("AUTOCLIP_YOUTUBE_API_KEY", SECRET)
    env.clock.set(NOW)
    res = research.run(env.conn, env.cfg, now=NOW, api_client=FakeApiClient(SECRET))
    assert res.status in ("ok", "partial") and boundary.options, "the wrapper around yt-dlp made the requests"
    assert row(env, w) is not None
    for opts in boundary.options:
        for banned in ("cookiefile", "cookiesfrombrowser", "username", "password", "proxy"):
            assert banned not in opts, f"{banned} must never be passed"
        assert opts.get("quiet") is True and opts.get("no_warnings") is True and opts.get("skip_download") is True
        assert opts.get("socket_timeout") == 20 and opts.get("retries") == 2 and opts.get("ignoreerrors") is False
        assert SECRET not in json.dumps(opts, default=str)
    flat = [o for o in boundary.options if o.get("extract_flat")]
    assert flat and all(o["extract_flat"] == "in_playlist" and isinstance(o.get("playlistend"), int) and o["playlistend"] >= 1
                        for o in flat)
    assert len(boundary.options) == len(boundary.urls), "one options dict per request"
    for opts, url in zip(boundary.options, boundary.urls):
        if url.endswith(("/videos", "/streams")):
            assert opts.get("extract_flat") == "in_playlist" and opts.get("playlistend") == 30, "channel_scan_n newest videos per tab"
    assert any(not o.get("extract_flat") for o in boundary.options), "details are read with the full extractor"
    assert fx.total > 0


def test_research_never_downloads_media(renv_factory, monkeypatch):
    from autoclip import research

    env, fx, w = one(renv_factory)
    install_ytdlp(monkeypatch, fx)
    env.clock.set(NOW)
    research.run(env.conn, env.cfg, now=NOW)
    names = {p.name for p in env.home.rglob("*") if p.is_file()}
    assert not any(n.endswith((".mp4", ".webm", ".m4a", ".mkv", ".part")) for n in names)
