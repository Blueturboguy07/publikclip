"""What the rest of autoclip and the owner see of a suggestion (RESEARCH.md 7, 8.1 to 8.4, 10, 11).

AC-6, AC-11, AC-22, AC-23, AC-27, E18 to E21. Rows are seeded straight into the documented table, so these tests do not
depend on the run; the digest tests that need a research run take it from a real run on a fake channel.
"""
from __future__ import annotations

import itertools
import json
import re
from datetime import timedelta

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (NOW, FakeExtractor, add_case_channel, hours, insert_suggestion, iso, no_dash, parse_ts,
                         research_class)

URL = "https://www.youtube.com/watch?v={}"
BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500}
STATUSES = ("new", "queued", "used", "dismissed", "expired")
ALLOWED = {("new", "queued"), ("new", "dismissed"), ("queued", "used"), ("queued", "new"), ("queued", "dismissed"),
           ("dismissed", "new"), ("new", "expired"), ("queued", "expired"), ("expired", "new")}
MOMENTS = [{"start_s": 715, "end_s": 797, "weight": 1.0, "origin": "heatmap", "note": "replay peak"},
           {"start_s": 1795, "end_s": 1841, "weight": 0.6, "origin": "chapter", "note": "Q and A"}]
HINT_KEYS = {"start_s", "end_s", "weight"}


def row(env, status="new", **kw):
    """One source row for cr-1 (a campaign that exists and is eligible)."""
    n = row.n = getattr(row, "n", 0) + 1
    url = kw.pop("url", URL.format(f"vid{n:08d}"))
    return url, insert_suggestion(env.conn, kw.pop("cid", "cr-1"), kw.pop("kind", "source"), url, status=status, **kw)


@pytest.fixture
def env(renv_factory):
    e = renv_factory(research=dict(BIG))
    e.add_campaign("cr-1", urls=["https://www.youtube.com/@TheTourPodcast"], score=80.0)
    return e


def status_of(env, sid_):
    return env.rows("SELECT status FROM research_suggestions WHERE id=?", (sid_,))[0]["status"]


# ---------------------------------------------------------------------------------------------------------------
# AC-22: transitions
# ---------------------------------------------------------------------------------------------------------------
RUN_OWNED = {("new", "expired"), ("queued", "expired"), ("expired", "new")}   # 8.4 says "by run": see the run tests


@pytest.mark.parametrize("frm,to", [p for p in itertools.product(STATUSES, STATUSES) if p not in RUN_OWNED])
def test_ac22_every_transition_of_the_table_and_only_those(env, frm, to):
    from autoclip import research

    BadState = research_class("BadState")
    _u, rid = row(env, frm)
    if (frm, to) in ALLOWED:
        out = research.set_status(env.conn, rid, to)
        assert out.status == to and status_of(env, rid) == to
    else:
        with pytest.raises(BadState):
            research.set_status(env.conn, rid, to)
        assert status_of(env, rid) == frm, "an illegal transition changes nothing"


def test_ac22_an_unknown_status_word_is_a_bad_state(env):
    from autoclip import research

    _u, rid = row(env, "new")
    with pytest.raises(research_class("BadState")):
        research.set_status(env.conn, rid, "archived")
    assert status_of(env, rid) == "new"


def test_ac22_used_is_terminal_for_every_wrapper(env):
    from autoclip import research

    BadState = research_class("BadState")
    _u, rid = row(env, "used")
    for fn in (research.dismiss, research.restore):
        with pytest.raises(BadState):
            fn(env.conn, rid)
    with pytest.raises(BadState):
        research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert status_of(env, rid) == "used"


def test_ac22_dismiss_and_restore_wrappers_follow_the_table(env):
    from autoclip import research

    _u, a = row(env, "new")
    _u, b = row(env, "queued")
    assert research.dismiss(env.conn, a).status == "dismissed"
    assert research.restore(env.conn, a).status == "new"
    assert research.dismiss(env.conn, b).status == "dismissed"
    assert research.restore(env.conn, b).status == "new"
    BadState = research_class("BadState")
    with pytest.raises(BadState):
        research.restore(env.conn, a)


def test_ac22_a_reference_can_be_dismissed_and_restored(env):
    from autoclip import research

    _u, rid = row(env, "new", kind="reference")
    assert research.dismiss(env.conn, rid).status == "dismissed"
    assert research.restore(env.conn, rid).status == "new"


def test_a_status_change_moves_updated_at_and_keeps_created_at(env):
    from autoclip import research

    _u, rid = row(env, "new")
    before = env.rows("SELECT created_at, updated_at FROM research_suggestions WHERE id=?", (rid,))[0]
    env.clock.set(NOW + hours(2))
    research.dismiss(env.conn, rid)
    after = env.rows("SELECT created_at, updated_at FROM research_suggestions WHERE id=?", (rid,))[0]
    assert after["created_at"] == before["created_at"]
    assert parse_ts(after["updated_at"]) >= parse_ts(before["updated_at"])


def test_unknown_ids_raise_unknown_suggestion_or_give_none(env):
    from autoclip import research

    Unknown = research_class("UnknownSuggestion")
    assert research.get_suggestion(env.conn, "000000000000") is None
    for call in (lambda: research.set_status(env.conn, "000000000000", "queued"),
                 lambda: research.dismiss(env.conn, "000000000000"),
                 lambda: research.restore(env.conn, "000000000000"),
                 lambda: research.queue(env.conn, env.cfg, "000000000000", mode="app", now=NOW)):
        with pytest.raises(Unknown):
            call()


# ---------------------------------------------------------------------------------------------------------------
# reading rows back
# ---------------------------------------------------------------------------------------------------------------
def test_get_suggestion_returns_the_row_with_typed_moments_and_metrics(env):
    from autoclip import research

    url, rid = row(env, "new", score=30.0, title="Episode 212", channel="The Tour Podcast", moments=MOMENTS,
                   metrics={"views": 3360, "ratio": 7.0}, reason="why", stale=1)
    s = research.get_suggestion(env.conn, rid)
    assert (s.id, s.campaign_id, s.kind, s.source_url, s.status, s.stale) == (rid, "cr-1", "source", url, "new", 1)
    assert (s.title, s.channel_name, s.score, s.reason) == ("Episode 212", "The Tour Podcast", 30.0, "why")
    assert [(m.start_s, m.end_s, m.weight, m.origin, m.note) for m in s.moments] == \
           [(715, 797, 1.0, "heatmap", "replay peak"), (1795, 1841, 0.6, "chapter", "Q and A")]
    assert s.metrics["views"] == 3360 and s.metrics["ratio"] == 7.0


def test_list_suggestions_filters_and_limits(env):
    from autoclip import research

    env.add_campaign("cr-2", title="Clip the Tour Podcast two", urls=["https://www.youtube.com/@x"], score=70.0)
    row(env, "new"), row(env, "queued"), row(env, "dismissed"), row(env, "used"), row(env, "expired")
    row(env, "new", kind="reference")
    row(env, "new", cid="cr-2")
    default = research.list_suggestions(env.conn)
    assert {s.status for s in default} == {"new", "queued"}, "the default is what is still open"
    assert len(default) == 4
    assert {s.campaign_id for s in research.list_suggestions(env.conn, campaign_id="cr-2")} == {"cr-2"}
    assert {s.kind for s in research.list_suggestions(env.conn, kind="reference")} == {"reference"}
    every = research.list_suggestions(env.conn, statuses=STATUSES, limit=100)
    assert len(every) == 7
    assert len(research.list_suggestions(env.conn, statuses=STATUSES, limit=3)) == 3
    only = research.list_suggestions(env.conn, statuses=("dismissed", "used"), campaign_id="cr-1", kind="source")
    assert {s.status for s in only} == {"dismissed", "used"}


# ---------------------------------------------------------------------------------------------------------------
# AC-23 / E19 to E21: queue
# ---------------------------------------------------------------------------------------------------------------
def hints_path(env, rid):
    return env.home / "research" / "hints" / f"{rid}.json"


def test_ac23_queue_writes_the_hints_file_sets_queued_and_reports_it(env):
    from autoclip import research

    url, rid = row(env, "new", moments=MOMENTS, metrics={"duration_s": 3600})
    out = research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert (out.id, out.already_queued, out.mode, out.campaign_id, out.source_url) == (rid, False, "app", "cr-1", url)
    assert str(out.hints_file) == str(hints_path(env, rid))
    doc = json.loads(hints_path(env, rid).read_text())
    assert set(doc) == {"source_url", "campaign_id", "moment_hints", "reference_hooks"}
    assert doc["source_url"] == url and doc["campaign_id"] == "cr-1"
    assert doc["moment_hints"] == [{"start_s": 715, "end_s": 797, "weight": 1.0},
                                   {"start_s": 1795, "end_s": 1841, "weight": 0.6}]
    assert out.moment_hints == doc["moment_hints"] and out.reference_hooks == doc["reference_hooks"] == []
    assert status_of(env, rid) == "queued"


def test_ac23_e19_queue_twice_is_not_an_error_and_gives_the_same_file(env):
    from autoclip import research

    _u, rid = row(env, "new", moments=MOMENTS)
    first = research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    body = hints_path(env, rid).read_text()
    second = research.queue(env.conn, env.cfg, rid, mode="app", now=NOW + hours(1))
    assert first.already_queued is False and second.already_queued is True
    assert str(second.hints_file) == str(first.hints_file) and hints_path(env, rid).read_text() == body
    assert status_of(env, rid) == "queued"


def test_queue_hints_hold_the_moments_of_references_related_to_that_source(env):
    from autoclip import research

    url, rid = row(env, "new", moments=MOMENTS[:1], metrics={"duration_s": 3600})
    ref_moments = [{"start_s": 120, "end_s": 150, "weight": 0.5, "origin": "reference", "note": "same bit"}]
    row(env, "new", kind="reference", related=url, moments=ref_moments, title="She cried at the 40 minute mark")
    row(env, "new", kind="reference", related=URL.format("someothersrc"), moments=[
        {"start_s": 900, "end_s": 930, "weight": 0.5, "origin": "reference", "note": "other video"}])
    out = research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    got = sorted((h["start_s"], h["end_s"], h["weight"]) for h in out.moment_hints)
    assert got == [(120, 150, 0.5), (715, 797, 1.0)]
    assert all(set(h) == HINT_KEYS for h in out.moment_hints)
    assert sorted(out.reference_hooks) == sorted(["She cried at the 40 minute mark", "A video"]), \
        "hooks are the campaign's best proof clips, not only the ones that point at this source"


def test_queue_mode_auto_follows_the_heartbeat_and_the_work_order(renv_factory):
    from autoclip import db, loop, research

    env = renv_factory(research=dict(BIG), settings={"top_n_campaigns": 1})
    env.add_campaign("cr-1", title="Clip the Tour Podcast", urls=["https://www.youtube.com/@a"], score=80.0)
    env.add_campaign("cr-low", title="Clip the Tour Podcast low", urls=["https://www.youtube.com/@b"], score=20.0)
    assert [c.id for _l, _r, c in loop.report_order(env.conn, env.cfg, NOW)[0]] == ["cr-1"], "precondition"
    results = {}
    for label, minutes, cid in (("fresh", 9, "cr-1"), ("old", 11, "cr-1"), ("none", None, "cr-1"), ("offlist", 3, "cr-low")):
        if minutes is None:
            env.conn.execute("DELETE FROM kv WHERE key='heartbeat'")
        else:
            db.kv_set(env.conn, "heartbeat", iso(NOW - timedelta(minutes=minutes)))
        env.conn.commit()
        _u, rid = row(env, "new", cid=cid)
        results[label] = research.queue(env.conn, env.cfg, rid, mode="auto", now=NOW).mode
    assert results == {"fresh": "loop", "old": "app", "none": "app", "offlist": "app"}


@pytest.mark.parametrize("mode", ["loop", "app"])
def test_an_explicit_mode_is_kept_and_both_modes_mark_the_row_queued(env, mode):
    from autoclip import research

    _u, rid = row(env, "new")
    assert research.queue(env.conn, env.cfg, rid, mode=mode, now=NOW).mode == mode
    assert status_of(env, rid) == "queued"


@pytest.mark.parametrize("how", ["status_gated", "status_done", "ended"])
def test_queue_refuses_a_campaign_that_is_no_longer_eligible(renv_factory, how):
    from autoclip import research

    env = renv_factory(research=dict(BIG))
    over = {"status_gated": {"status": "gated"}, "status_done": {"status": "done"},
            "ended": {"ends_at": "2026-11-20T00:00:00+00:00"}}[how]
    env.add_campaign("cr-1", urls=["https://www.youtube.com/@a"], **over)
    _u, rid = row(env, "new")
    with pytest.raises(research_class("CampaignNotEligible")):
        research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert status_of(env, rid) == "new"
    assert not hints_path(env, rid).exists()


@pytest.mark.parametrize("status", ["dismissed", "expired"])
def test_queue_of_a_row_that_cannot_move_to_queued_is_a_bad_state(env, status):
    from autoclip import research

    _u, rid = row(env, status)
    with pytest.raises(research_class("BadState")):
        research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert status_of(env, rid) == status


def test_e20_queue_on_a_reference_without_a_related_source_is_refused_and_changes_nothing(env):
    from autoclip import research

    _u, rid = row(env, "new", kind="reference", title="A proof clip")
    with pytest.raises(research_class("ReferenceNotQueueable")):
        research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert status_of(env, rid) == "new" and not hints_path(env, rid).exists()


def test_e20_a_related_url_without_a_source_row_is_not_enough(env):
    from autoclip import research

    _u, rid = row(env, "new", kind="reference", related=URL.format("norowforthis"))
    with pytest.raises(research_class("ReferenceNotQueueable")):
        research.queue(env.conn, env.cfg, rid, mode="app", now=NOW)
    assert status_of(env, rid) == "new"


def test_e21_ac11_queue_on_a_reference_queues_its_related_source_and_never_hands_out_the_reference_url(env):
    from autoclip import research

    src_url, src_id = row(env, "new", moments=MOMENTS[:1], metrics={"duration_s": 3600})
    ref_url, ref_id = row(env, "new", kind="reference", related=src_url, title="Same bit, 2k followers",
                          moments=[{"start_s": 300, "end_s": 330, "weight": 0.5, "origin": "reference", "note": ""}])
    out = research.queue(env.conn, env.cfg, ref_id, mode="app", now=NOW)
    assert out.source_url == src_url != ref_url
    assert out.id == src_id
    assert status_of(env, src_id) == "queued" and status_of(env, ref_id) == "new"
    assert (300, 330) in {(h["start_s"], h["end_s"]) for h in out.moment_hints}, "the reference moments ride along"
    assert out.reference_hooks == ["Same bit, 2k followers"]
    doc = json.loads(hints_path(env, src_id).read_text())
    assert doc["source_url"] == src_url and ref_url not in json.dumps(doc["moment_hints"])


# ---------------------------------------------------------------------------------------------------------------
# 7.1 / 7.2: preferred_urls, source_priority
# ---------------------------------------------------------------------------------------------------------------
def test_preferred_urls_orders_queued_first_then_score_and_skips_everything_else(env):
    from autoclip import research

    n1, _ = row(env, "new", score=50.0)
    n2, _ = row(env, "new", score=40.0)
    q1, _ = row(env, "queued", score=5.0)
    row(env, "queued", score=99.0, requires_join=True)
    row(env, "dismissed", score=80.0)
    row(env, "expired", score=70.0)
    row(env, "used", score=60.0)
    row(env, "new", score=90.0, kind="reference")
    assert research.preferred_urls(env.conn, "cr-1", limit=10) == [q1, n1, n2]
    assert research.preferred_urls(env.conn, "cr-1", limit=2) == [q1, n1]
    assert research.preferred_urls(env.conn, "cr-1") == [q1, n1, n2], "the default limit is 3"


def test_preferred_urls_is_empty_for_other_campaigns_and_when_nothing_is_there(env):
    from autoclip import research

    row(env, "new", score=50.0)
    assert research.preferred_urls(env.conn, "cr-other", limit=5) == []
    assert research.preferred_urls(env.conn, "cr-1", limit=0) == []


def test_ac10_preferred_urls_never_returns_requires_join_rows(env):
    from autoclip import research

    row(env, "queued", score=90.0, requires_join=True)
    row(env, "new", score=80.0, requires_join=True)
    assert research.preferred_urls(env.conn, "cr-1", limit=5) == []


def test_preferred_urls_with_an_owner_override_is_authoritative(renv_factory):
    from autoclip import research

    env = renv_factory(research={**BIG, "allowed_sources": {"cr-1": ["https://www.youtube.com/@TheTourPodcast"]}})
    env.add_campaign("cr-1", urls=[], score=80.0)
    u, _ = row(env, "new", score=50.0)
    assert research.preferred_urls(env.conn, "cr-1", limit=5) == [u]


def test_source_priority_is_the_score_plus_1000_when_queued_and_0_without_a_row(env):
    from autoclip import research

    qu, _ = row(env, "queued", score=12.5)
    nu, _ = row(env, "new", score=30.0)
    assert research.source_priority(env.conn, "cr-1", qu) == 1012.5
    assert research.source_priority(env.conn, "cr-1", nu) == 30.0
    assert research.source_priority(env.conn, "cr-1", URL.format("never_seen_1")) == 0
    assert research.source_priority(env.conn, "cr-other", qu) == 0, "priorities are per campaign"


def test_a_queued_low_score_beats_a_new_high_score(env):
    from autoclip import research

    low, _ = row(env, "queued", score=1.0)
    high, _ = row(env, "new", score=300.0)
    assert research.source_priority(env.conn, "cr-1", low) > research.source_priority(env.conn, "cr-1", high)


# ---------------------------------------------------------------------------------------------------------------
# moment_hints and reference_hooks
# ---------------------------------------------------------------------------------------------------------------
def test_moment_hints_have_exactly_start_end_weight(env):
    from autoclip import research

    url, _ = row(env, "new", moments=MOMENTS)
    hints = research.moment_hints(env.conn, "cr-1", url)
    assert hints == [{"start_s": 715, "end_s": 797, "weight": 1.0}, {"start_s": 1795, "end_s": 1841, "weight": 0.6}]


def test_moment_hints_are_empty_for_an_unknown_source_or_a_row_without_moments(env):
    from autoclip import research

    url, _ = row(env, "new")
    assert research.moment_hints(env.conn, "cr-1", url) == []
    assert research.moment_hints(env.conn, "cr-1", URL.format("unknownsrc1")) == []


def test_moment_hints_add_the_moments_of_references_that_point_at_the_source(env):
    from autoclip import research

    url, _ = row(env, "new", moments=MOMENTS[:1])
    row(env, "new", kind="reference", related=url,
        moments=[{"start_s": 40, "end_s": 70, "weight": 0.5, "origin": "reference", "note": ""}])
    got = {(h["start_s"], h["end_s"]) for h in research.moment_hints(env.conn, "cr-1", url)}
    assert got == {(715, 797), (40, 70)}


def test_reference_hooks_are_titles_cut_to_80_best_first_and_at_most_the_limit(env):
    from autoclip import research

    long_title = "She walked on stage with nothing and left with a standing ovation: " + "x" * 60
    row(env, "new", kind="reference", score=60.0, title=long_title)
    row(env, "new", kind="reference", score=50.0, title="Second best proof clip")
    row(env, "new", kind="reference", score=40.0, title="Third best")
    row(env, "new", kind="reference", score=10.0, title="Fourth, never shown")
    row(env, "new", kind="source", score=99.0, title="A source is not a hook")
    hooks = research.reference_hooks(env.conn, "cr-1", limit=3)
    assert hooks == [long_title[:80], "Second best proof clip", "Third best"]
    assert len(hooks[0]) == 80
    assert research.reference_hooks(env.conn, "cr-1", limit=1) == [long_title[:80]]
    assert research.reference_hooks(env.conn, "cr-1") == hooks, "the default limit is 3"


def test_reference_hooks_is_an_empty_list_when_there_are_none(env):
    from autoclip import research

    row(env, "new", kind="source")
    assert research.reference_hooks(env.conn, "cr-1", limit=3) == []
    assert research.reference_hooks(env.conn, "cr-unknown", limit=3) == []


# ---------------------------------------------------------------------------------------------------------------
# section 10: attribution
# ---------------------------------------------------------------------------------------------------------------
def seed_clip_from(env, suggestion_id, url, *, clip_id="clip0001", sha="a" * 64):
    from autoclip import db
    from autoclip.types import ClipRecord, Source

    db.save_source(env.conn, Source(campaign_id="cr-1", path="/tmp/autoclip-src.mp4", sha256=sha))
    db.save_clip(env.conn, ClipRecord(id=clip_id, campaign_id="cr-1", source_sha256=sha, path="/tmp/autoclip-clip.mp4"))
    env.conn.execute("INSERT INTO source_origin(sha256,campaign_id,video_url,suggestion_id,created_at) VALUES (?,?,?,?,?)",
                     (sha, "cr-1", url, suggestion_id, iso(NOW)))
    env.conn.commit()


def test_attribution_names_the_suggestion_behind_a_clip(env):
    from autoclip import research

    parts = {"vel": 3.0, "recency_w": 1.0, "length_w": 1.0, "rising_w": 1.25, "conf_w": 1.0}
    url, rid = row(env, "queued", score=41.88, moments=MOMENTS,
                   metrics={"ratio": 7.0, "momentum": 2.0, "recent_vph": 140.0, "score_parts": parts})
    seed_clip_from(env, rid, url)
    a = research.attribution(env.conn, "clip0001")
    assert a["suggestion_id"] == rid and a["kind"] == "source"
    assert a["score"] == 41.88 and a["ratio"] == 7.0
    assert a["rising"] is True
    assert sorted(set(a["moment_origins"])) == ["chapter", "heatmap"]
    assert a["used_hints"] is True


def test_attribution_of_a_slow_riser_without_moments(env):
    from autoclip import research

    parts = {"vel": 3.0, "recency_w": 1.0, "length_w": 1.0, "rising_w": 1.0, "conf_w": 1.0}
    url, rid = row(env, "new", score=30.0, moments=[], metrics={"ratio": 7.0, "momentum": None, "score_parts": parts})
    seed_clip_from(env, rid, url)
    a = research.attribution(env.conn, "clip0001")
    assert a["rising"] is False and a["moment_origins"] == [] and a["used_hints"] is False


def test_attribution_is_none_for_a_clip_nobody_researched_and_for_an_unknown_clip(env):
    from autoclip import db, research
    from autoclip.types import ClipRecord, Source

    db.save_source(env.conn, Source(campaign_id="cr-1", path="/tmp/other.mp4", sha256="b" * 64))
    db.save_clip(env.conn, ClipRecord(id="clip0002", campaign_id="cr-1", source_sha256="b" * 64, path="/tmp/other-clip.mp4"))
    assert research.attribution(env.conn, "clip0002") is None
    assert research.attribution(env.conn, "no-such-clip") is None


# ---------------------------------------------------------------------------------------------------------------
# AC-6 / AC-27: the digest section
# ---------------------------------------------------------------------------------------------------------------
SLOW = dict(age_h=48, views=500)        # under min_source_views: a run that finds nothing to suggest
FAST = dict(age_h=48, views=3360)


def digest_env(renv_factory, n=1, cand=SLOW, research=None, titles=None, home_name="home"):
    env = renv_factory(research={**BIG, **(research or {})}, home_name=home_name)
    fx = FakeExtractor(env.vt)
    for i in range(n):
        w = add_case_channel(fx, f"dig{i}", cand)
        title = (titles or {}).get(i, f"Clip the Tour Podcast {i + 1}")
        env.add_campaign(f"cr-{i + 1}", title=title, urls=[w.url], score=90.0 - 10 * i)
    return env, fx


def lines_at(env, when, limit=5):
    from autoclip import research

    return research.digest_lines(env.conn, env.cfg, when, limit=limit)


def test_digest_lines_is_empty_when_research_never_ran(renv_factory):
    env, _fx = digest_env(renv_factory)
    assert lines_at(env, NOW) == []


def test_digest_lines_is_empty_when_research_is_disabled(renv_factory):
    env, _fx = digest_env(renv_factory, research={"enabled": False})
    env.conn.execute("INSERT INTO research_runs(id,started_at,finished_at,status,stats_json) VALUES ('r1',?,?,'ok','{}')",
                     (iso(NOW), iso(NOW)))
    row(env, "new", title="Saved from before")
    assert lines_at(env, NOW + hours(2)) == []


def test_digest_says_nothing_new_when_a_run_found_nothing(renv_factory):
    env, fx = digest_env(renv_factory)
    env.run(fx)
    assert lines_at(env, NOW + hours(5)) == ["Research: nothing new (last run 5 hours ago, 1 campaigns checked)."]


def test_digest_says_days_after_48_hours(renv_factory):
    env, fx = digest_env(renv_factory)
    env.run(fx)
    assert lines_at(env, NOW + hours(72)) == ["Research: nothing new (last run 3 days ago, 1 campaigns checked)."]


def test_ac6_the_digest_line_has_the_documented_shape_character_for_character(renv_factory):
    env, fx = digest_env(renv_factory, cand=FAST, titles={0: "Clip the Tour Podcast: the full interview series"})
    env.run(fx)
    r = next(iter(env.suggestions("cr-1", kind="source").values()))
    lines = lines_at(env, NOW + hours(5))
    assert lines[0] == "Research: what to make next (checked 5 hours ago, 1 campaigns):"
    expected = f"  1. [Clip the Tour Podcast: the ful] {r.title[:50]} by {r.channel_name} (score {r.score:.1f}): {r.reason}"
    assert "Clip the Tour Podcast: the ful]" in expected and len(expected) <= 220
    assert lines[1] == expected
    assert len(lines) == 2


def seeded_digest_world(renv_factory):
    env, fx = digest_env(renv_factory, n=3)
    env.run(fx)
    return env


def vtitles(lines):
    return [m.group(1) for m in (re.search(r"\] (.+?) by ", ln) for ln in lines) if m]


def test_ac6_digest_orders_queued_first_then_work_order_then_score_with_two_per_campaign_and_five_in_all(renv_factory):
    env = seeded_digest_world(renv_factory)
    for cid, base in (("cr-1", 50), ("cr-2", 50), ("cr-3", 50)):
        for k in range(3):
            row(env, "new", cid=cid, score=float(base - 10 * k), title=f"{cid} video {k}", channel="Chan")
    row(env, "queued", cid="cr-3", score=10.0, title="cr-3 queued", channel="Chan")
    row(env, "new", cid="cr-1", kind="reference", score=99.0, title="a proof clip", metrics={"followers": 900, "views": 12000})
    lines = lines_at(env, NOW + hours(1))
    body = [ln for ln in lines if re.match(r"^\s+\d+\. \[", ln)]
    assert vtitles(body) == ["cr-3 queued", "cr-1 video 0", "cr-1 video 1", "cr-2 video 0", "cr-2 video 1"]
    assert [ln.split(".")[0].strip() for ln in body] == ["1", "2", "3", "4", "5"]
    assert not any("proof clip" in ln for ln in body), "kind source only"


def test_digest_limit_is_respected(renv_factory):
    env = seeded_digest_world(renv_factory)
    for k in range(4):
        row(env, "new", cid="cr-1", score=40.0 - k, title=f"limit video {k}")
    body = [ln for ln in lines_at(env, NOW + hours(1), limit=1) if re.match(r"^\s+\d+\. \[", ln)]
    assert len(body) == 1


def test_digest_skips_dismissed_used_and_expired_rows(renv_factory):
    env = seeded_digest_world(renv_factory)
    row(env, "dismissed", cid="cr-1", score=90.0, title="dismissed one")
    row(env, "used", cid="cr-1", score=80.0, title="used one")
    row(env, "expired", cid="cr-1", score=70.0, title="expired one")
    row(env, "new", cid="cr-1", score=10.0, title="the only live one")
    assert vtitles(lines_at(env, NOW + hours(1))) == ["the only live one"]


def test_digest_line_with_moments_and_the_220_character_cut(renv_factory):
    env = seeded_digest_world(renv_factory)
    row(env, "new", cid="cr-1", score=40.0, title="Moments video", moments=MOMENTS[:1], reason="Short reason.")
    row(env, "new", cid="cr-2", score=40.0, title="Long reason video", reason="word " * 120)
    lines = [ln for ln in lines_at(env, NOW + hours(1)) if re.match(r"^\s+\d+\. \[", ln)]
    short = next(ln for ln in lines if "Moments video" in ln)
    assert "Moments: 11:55-13:17" in short
    assert short.index("Short reason.") < short.index("Moments: 11:55-13:17")
    cut = next(ln for ln in lines if "Long reason video" in ln)
    assert len(cut) == 220


def test_digest_references_line(renv_factory):
    env = seeded_digest_world(renv_factory)
    row(env, "new", cid="cr-1", score=20.0, title="A source video", channel="Chan")
    row(env, "new", kind="reference", cid="cr-1", score=35.0, title="A very long title about a small account " + "z" * 40,
        metrics={"followers": 2000, "views": 60000})
    row(env, "new", kind="reference", cid="cr-1", score=12.0, title="Lesser", metrics={"followers": 500, "views": 9000})
    lines = lines_at(env, NOW + hours(1))
    best = ("A very long title about a small account " + "z" * 40)[:40]
    assert lines[-1] == (f'  References saved: 2 proof clips, best: "{best}" (2,000 followers, 60,000 views). '
                         "Look only, never re-uploaded.")


def test_digest_paused_line_while_a_host_is_cooling_down(renv_factory):
    from autoclip import db

    env = seeded_digest_world(renv_factory)
    row(env, "new", cid="cr-1", score=40.0, title="saved before the slowdown")
    until = NOW + hours(3)
    db.kv_set(env.conn, "research:cooldown_until:youtube.com", iso(until))
    env.conn.commit()
    lines = lines_at(env, NOW + hours(1))
    paused = f"Research: paused until {until.astimezone():%H:%M} (YouTube asked us to slow down), showing saved results."
    assert paused in lines
    assert any("saved before the slowdown" in ln for ln in lines), "saved results are still shown"
    later = lines_at(env, NOW + hours(4))
    assert not any(ln.startswith("Research: paused") for ln in later)


def test_ac27_digest_build_has_the_section_between_campaigns_and_needs_you_and_adds_no_needs_you_item(renv_factory):
    from autoclip import digest

    env, fx = digest_env(renv_factory, cand=FAST)
    before_lines = digest.build(env.conn, env.cfg).splitlines()
    before_needs = before_lines[next(i for i, ln in enumerate(before_lines) if ln.startswith("Needs you:")):]
    env.run(fx)
    text = digest.build(env.conn, env.cfg)
    lines = text.splitlines()
    i_clips = next(i for i, ln in enumerate(lines) if ln.startswith("Clips ready:"))
    i_res = next(i for i, ln in enumerate(lines) if ln.startswith("Research: what to make next"))
    i_need = next(i for i, ln in enumerate(lines) if ln.startswith("Needs you:"))
    assert i_clips < i_res < i_need
    errs = [i for i, ln in enumerate(lines) if ln.startswith("Errors last 24 h")]
    assert all(i_res < i for i in errs)
    needs = lines[i_need:]
    assert needs == before_needs, f"research added or changed Needs you items: {before_needs!r} -> {needs!r}"
    home_paths = {str(env.cfg.home), str(env.cfg.home.resolve())}
    cleaned_needs = []
    for ln in needs:
        for hp in home_paths:
            ln = ln.replace(hp, "<HOME>")
        cleaned_needs.append(ln)
    assert not any("esearch" in ln for ln in cleaned_needs), f"research is never an owner action: {needs!r}"
    no_dash(text)


def test_ac27_digest_build_omits_the_section_when_disabled_or_never_run(renv_factory):
    from autoclip import digest

    env, fx = digest_env(renv_factory, cand=FAST)
    assert "Research:" not in digest.build(env.conn, env.cfg), "never run"
    env2, fx2 = digest_env(renv_factory, cand=FAST, research={"enabled": False}, home_name="home2")
    env2.run(fx2)
    assert "Research:" not in digest.build(env2.conn, env2.cfg), "disabled"
