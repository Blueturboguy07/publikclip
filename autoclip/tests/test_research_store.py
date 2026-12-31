"""Schema and the hard constraint HC-3 (RESEARCH.md 5, 6.10; AC-12, AC-11 part, HC-1, HC-3, HC-5).

Research owns its own tables and a fixed set of kv keys. Everything the posting side relies on (campaigns, clips, posts,
submissions, metrics, account_events, pacing, the clip buffer) must be byte for byte what it was.
"""
from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (NOW, PROTECTED_TABLES, RESEARCH_TABLES, TOUR_URL, FakeExtractor, add_case_channel, add_tour_world,
                         hours, insert_suggestion, iso, research_class, sid)

BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500}
FAST = dict(age_h=48, views=3360)
ALLOWED_KV_PREFIXES = ("last:research", "research:cooldown_until:", "research:cooldown_level:", "research:last_checked:",
                       "research:api_units:", "heartbeat")


def seeded_env(renv_factory, **kw):
    accounts = [{"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(NOW - timedelta(days=12))}]
    env = renv_factory(research={**BIG, **kw.pop("research", {})}, accounts=accounts, **kw)
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL], score=80.0)
    env.seed_activity()
    return env, fx


# ---------------------------------------------------------------------------------------------------------------
# schema (section 5): part of db.SCHEMA, so a plain connect creates it
# ---------------------------------------------------------------------------------------------------------------
def test_the_research_tables_come_from_the_normal_database_schema(renv):
    assert set(RESEARCH_TABLES) <= renv.native_tables, "db.SCHEMA must create every research table without any help"


def test_connecting_twice_is_harmless_and_keeps_rows(renv_factory):
    from autoclip import db

    env = renv_factory()
    insert_suggestion(env.conn, "cr-1", "source", "https://www.youtube.com/watch?v=abcdefghijk")
    again = db.connect(env.cfg)
    try:
        assert again.execute("SELECT COUNT(*) AS n FROM research_suggestions").fetchone()["n"] == 1
    finally:
        again.close()


def test_suggestion_defaults_and_the_columns_of_the_spec(renv):
    renv.conn.execute("INSERT INTO research_suggestions(id,campaign_id,kind,source_url,platform,score,reason,created_at,updated_at) "
                      "VALUES ('x1','cr-1','source','https://www.youtube.com/watch?v=aaaaaaaaaaa','youtube',1.5,'why','t','t')")
    row = renv.rows("SELECT * FROM research_suggestions WHERE id='x1'")[0]
    assert row["status"] == "new" and row["stale"] == 0
    assert row["moments_json"] == "[]" and row["metrics_json"] == "{}"
    assert row["title"] == "" and row["channel_name"] == "" and row["channel_id"] == "" and row["thumbnail"] == ""
    assert row["related_source_url"] is None and row["run_id"] is None
    cols = {r["name"] for r in renv.rows("PRAGMA table_info(research_suggestions)")}
    assert cols >= {"id", "campaign_id", "kind", "source_url", "platform", "title", "channel_name", "channel_id", "thumbnail",
                    "score", "reason", "moments_json", "metrics_json", "related_source_url", "status", "stale", "run_id",
                    "created_at", "updated_at"}


@pytest.mark.parametrize("col,value", [("kind", "clip"), ("status", "maybe")])
def test_the_check_constraints_reject_unknown_kinds_and_statuses(renv, col, value):
    vals = {"kind": "source", "status": "new"}
    vals[col] = value
    with pytest.raises(sqlite3.IntegrityError):
        renv.conn.execute(
            "INSERT INTO research_suggestions(id,campaign_id,kind,source_url,platform,score,reason,status,created_at,updated_at) "
            "VALUES ('bad','cr-1',?,'https://www.youtube.com/watch?v=bbbbbbbbbbb','youtube',1,'why',?,'t','t')",
            (vals["kind"], vals["status"]))


def test_a_campaign_kind_and_url_exist_only_once(renv):
    url = "https://www.youtube.com/watch?v=ccccccccccc"
    insert_suggestion(renv.conn, "cr-1", "source", url)
    with pytest.raises(sqlite3.IntegrityError):
        insert_suggestion(renv.conn, "cr-1", "source", url, id="another-id")
    insert_suggestion(renv.conn, "cr-2", "source", url)
    insert_suggestion(renv.conn, "cr-1", "reference", url)
    assert renv.rows("SELECT COUNT(*) AS n FROM research_suggestions")[0]["n"] == 3


def test_the_snapshot_key_is_url_and_time(renv):
    renv.conn.execute("INSERT INTO research_snapshots(url,observed_at,views) VALUES ('u','t1',10)")
    renv.conn.execute("INSERT INTO research_snapshots(url,observed_at,views) VALUES ('u','t2',20)")
    with pytest.raises(sqlite3.IntegrityError):
        renv.conn.execute("INSERT INTO research_snapshots(url,observed_at,views) VALUES ('u','t1',30)")


# ---------------------------------------------------------------------------------------------------------------
# AC-12 / HC-3
# ---------------------------------------------------------------------------------------------------------------
def test_ac12_a_run_leaves_every_posting_table_untouched(renv_factory):
    env, fx = seeded_env(renv_factory)
    before = env.protected()
    assert all(before[t] for t in PROTECTED_TABLES), "precondition: every protected table holds rows"
    res = env.run(fx)
    assert res.status in ("ok", "partial") and res.suggestions
    assert env.protected() == before


def test_ac12_queue_dismiss_restore_and_mark_used_leave_them_untouched_too(renv_factory):
    from autoclip import research

    env, fx = seeded_env(renv_factory)
    res = env.run(fx)
    ids = [s.id for s in res.suggestions if s.kind == "source"]
    assert len(ids) >= 2
    before = env.protected()
    research.queue(env.conn, env.cfg, ids[0], mode="app", now=NOW)
    research.dismiss(env.conn, ids[1])
    research.restore(env.conn, ids[1])
    research.set_status(env.conn, ids[0], "used")
    assert env.protected() == before


def test_ac12_a_run_writes_only_research_tables_and_the_listed_kv_keys(renv_factory):
    env, fx = seeded_env(renv_factory)
    kv_before = {r["key"]: r["value"] for r in env.rows("SELECT * FROM kv")}
    env.run(fx)
    kv_after = {r["key"]: r["value"] for r in env.rows("SELECT * FROM kv")}
    changed = {k for k in kv_after if kv_after.get(k) != kv_before.get(k)} | (set(kv_before) - set(kv_after))
    assert changed, "a run does record something (last checked, last run)"
    stray = {k for k in changed if not k.startswith(ALLOWED_KV_PREFIXES)}
    assert not stray, f"research wrote kv keys outside its list: {sorted(stray)}"


def test_ac12_pacing_gives_the_same_answers_with_research_on_or_off(renv_factory):
    from autoclip.post import pacing

    answers = {}
    for enabled in (True, False):
        env, fx = seeded_env(renv_factory, research={"enabled": enabled}, home_name=f"home_{enabled}")
        env.seed.post("ig1", NOW - timedelta(hours=3), campaign_id="cr-1")
        env.conn.commit()
        before = pacing.next_slot(env.conn, env.cfg, "ig1", NOW)
        env.run(fx)
        after = pacing.next_slot(env.conn, env.cfg, "ig1", NOW)
        assert before == after
        answers[enabled] = after
    assert answers[True] == answers[False]


def test_ac12_the_clip_buffer_still_stops_clipping_when_research_has_queued_work(renv_factory):
    from autoclip import loop, research

    from autoclip import db

    env, fx = seeded_env(renv_factory)
    res = env.run(fx)
    db.set_campaign_status(env.conn, "cr-1", "joined")
    research.queue(env.conn, env.cfg, [s for s in res.suggestions if s.kind == "source"][0].id, mode="loop", now=NOW)
    base_buffer = env.cfg.clip_buffer
    n_ready = env.rows("SELECT COUNT(*) AS n FROM clips WHERE status='ready'")[0]["n"]
    for i in range(base_buffer - n_ready):
        env.seed.clip("cr-1", f"/tmp/autoclip-buffer-{i}.mp4")
    env.conn.commit()
    assert loop.heavy_job(env.cfg) == "buffer full"
    assert env.cfg.clip_buffer == base_buffer, "research never raises the buffer"


def test_hc3_research_never_calls_post_submit_join_or_pacing(renv_factory, monkeypatch):
    import importlib

    def boom(*a, **k):
        raise AssertionError("research must never call this")

    for mod_name, names in (("autoclip.post.pacing", ("next_slot", "explain_next_slot")), ("autoclip.post", ("post",)),
                            ("autoclip.submit.contentrewards", ("join_campaign", "submit")),
                            ("autoclip.submit", ("submit",)), ("autoclip.loop", ("join_stage",))):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        for n in names:
            if hasattr(mod, n):
                monkeypatch.setattr(mod, n, boom)
    env, fx = seeded_env(renv_factory)
    res = env.run(fx)
    assert res.status in ("ok", "partial") and res.suggestions


def test_hc3_an_existing_pause_file_does_not_stop_a_public_read_only_run(renv_factory):
    env, fx = seeded_env(renv_factory)
    (env.home / "PAUSE").write_text("paused by the owner")
    res = env.run(fx)
    assert res.status in ("ok", "partial") and res.suggestions


# ---------------------------------------------------------------------------------------------------------------
# HC-1: the reference guard
# ---------------------------------------------------------------------------------------------------------------
def test_assert_not_reference_raises_for_a_reference_url_in_any_spelling(renv):
    from autoclip import research

    Reupload = research_class("ReferenceReupload")
    insert_suggestion(renv.conn, "cr-1", "reference", "https://www.youtube.com/watch?v=refrefref01", status="new")
    for url in ("https://www.youtube.com/watch?v=refrefref01", "https://youtu.be/refrefref01?t=12",
                "https://m.youtube.com/watch?v=refrefref01&feature=share", "https://www.youtube.com/shorts/refrefref01"):
        with pytest.raises(Reupload):
            research.assert_not_reference(renv.conn, url)


def test_assert_not_reference_raises_even_after_the_reference_was_dismissed(renv):
    from autoclip import research

    Reupload = research_class("ReferenceReupload")
    insert_suggestion(renv.conn, "cr-1", "reference", "https://www.youtube.com/watch?v=refrefref02", status="dismissed")
    with pytest.raises(Reupload):
        research.assert_not_reference(renv.conn, "https://www.youtube.com/watch?v=refrefref02")


def test_assert_not_reference_lets_sources_and_unknown_urls_through(renv):
    from autoclip import research

    insert_suggestion(renv.conn, "cr-1", "source", "https://www.youtube.com/watch?v=srcsrcsrc01")
    research.assert_not_reference(renv.conn, "https://www.youtube.com/watch?v=srcsrcsrc01")
    research.assert_not_reference(renv.conn, "https://www.youtube.com/watch?v=neverseen01")
    research.assert_not_reference(renv.conn, "/Users/alex/footage/episode-212.mp4")


def test_a_run_never_offers_a_reference_video_as_a_source(renv_factory):
    """HC-1 at the data level: a proof clip is never also a source row, and its related source is the allowed video."""
    from researchkit import add_reference_world

    env = renv_factory(research={**BIG})
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    add_reference_world(fx)
    env.add_campaign("cr-1", urls=[TOUR_URL], score=80.0)
    env.run(fx)
    rows = env.suggestions("cr-1")
    refs = {u: r for u, r in rows.items() if r.kind == "reference"}
    srcs = {u for u, r in rows.items() if r.kind == "source"}
    assert srcs and not set(refs) & srcs
    for r in refs.values():
        assert r.related_source_url not in refs and r.related_source_url != r.source_url


def test_suggestion_ids_follow_the_documented_formula(renv_factory):
    env, fx = seeded_env(renv_factory)
    env.run(fx)
    rows = env.suggestions("cr-1")
    assert rows
    for url, r in rows.items():
        assert r.id == sid("cr-1", r.kind, url) and len(r.id) == 12
