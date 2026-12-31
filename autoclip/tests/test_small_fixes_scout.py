"""SF4 exercises actual scout adapters, scheduling and work consumers."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import httpx
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st
import pytest

from autoclip import campaignstatus, cli, clip, connections, db, loop, scout
from autoclip.scout import clipster, vyro
from autoclip.submit import vyro as vyro_api
from autoclip.types import Source
from conftest import MIDDAY
from nichekit import ready_clip

PROPERTY = settings(
    max_examples=10, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture],
    database=None,
)
MARKETPLACES = ("clipster", "vyro")
UNCONFIRMED = ("failed", "partial", "tripped", "empty")
ACCOUNTS = [{
    "id": "ig_sf4", "platform": "instagram", "handle": "localpodclips",
    "niche": "podcasts", "created_at": "2026-10-01T00:00:00+00:00",
}]
CID = {"clipster": "clipster-4f545f9f-5bd3-4aa9-8aec-89d4476ca75c", "vyro": "vyro-local-podcast"}
FOOTAGE = "https://www.youtube.com/watch?v=local000001"


def clipster_item():
    return {
        "id": CID["clipster"].removeprefix("clipster-"),
        "name": "Local Podcast",
        "description": "Cut a funny moment from the podcast.",
        "guidelines": [],
        "asset_links": [FOOTAGE],
        "caption_requirements": {},
        "post_examples": [],
        "allowed_platforms": ["instagram"],
        "require_sound_usage": False,
        "geo_rules": {},
        "minimum_engagement_percentage": 0,
        "minimum_submission_duration_seconds": 12,
        "rate_per_one_thousand_views": 3,
        "max_earnings": 20000,
    }


def vyro_item():
    return {
        "slug": "local-podcast",
        "name": "Local Podcast",
        "platforms": ["instagram"],
        "payoutConfig": {"rules": [{"rate": 3}]},
        "budget": {"value": 20000, "remaining": 19000},
        "requirements": {"brief": f"<p>Cut a funny moment from this podcast episode: {FOOTAGE}</p>"},
    }


class Marketplace:
    """Script one marketplace at its HTTP and rendered-page boundaries."""

    def __init__(self, patch):
        self.scenario = {}
        self.requests = []
        self.transport = httpx.MockTransport(self.respond)
        patch.setattr(scout, "PoliteClient", self.public_client)
        patch.setattr(clipster, "browser_catalog", lambda: [])
        patch.setattr(clipster, "browser_render", lambda url: "<html><main>Please sign in</main></html>")

        build = vyro_api.build_vyro_client

        def signed_http(cfg, client=None, *, sleep_fn=None):
            assert client is None
            http = httpx.Client(transport=self.transport)
            api, _, pace = build(cfg, http, sleep_fn=sleep_fn)
            return api, http, pace

        patch.setattr(vyro_api, "build_vyro_client", signed_http)

    def public_client(self):
        return scout.http.PoliteClient(min_interval_s=0, retries=0, transport=self.transport)

    def respond(self, request):
        url = str(request.url)
        self.requests.append(url)
        if url == clipster.PUBLIC_API_LIST_URL:
            outcome = self.scenario["clipster"]
            if outcome in {"failed", "tripped"}:
                return httpx.Response(503 if outcome == "failed" else 429)
            if outcome == "empty":
                return httpx.Response(200, json={"data": {"campaigns": []}})
            items = [clipster_item()] if outcome in {"seen", "partial_seen"} else []
            if outcome == "detail_tripped":
                items = [{"id": "different-campaign", "name": "Another Podcast"}]
            total = len(items) + (1 if outcome in {"partial", "partial_seen"} else 0)
            return httpx.Response(200, json={"data": {"campaigns": items, "total_campaigns_count": total}})
        if request.url.host == httpx.URL(clipster.PUBLIC_API_LIST_URL).host:
            return httpx.Response(429)
        if request.url.path == vyro_api.SOCIAL_ACCOUNTS_PATH:
            return httpx.Response(200, json={"data": [{
                "platform": "instagram", "username": "localpodclips", "status": "active",
            }]})
        if request.url.path == vyro.CATALOG_PATH:
            outcome = self.scenario["vyro"]
            if outcome in {"failed", "tripped"}:
                return httpx.Response(503 if outcome == "failed" else 429)
            if outcome == "empty":
                return httpx.Response(200, json={"data": None})
            items = [vyro_item()] if outcome in {"seen", "partial_seen"} else []
            total = len(items) + (1 if outcome in {"partial", "partial_seen"} else 0)
            return httpx.Response(200, json={"data": items, "meta": {"items": {"totalItems": total}}})
        if url == vyro.LIST_URL:
            return httpx.Response(200, text="<html><main>Please sign in</main></html>")
        pytest.fail(f"Unexpected HTTP request {request.method} {url}")


def connect_vyro(env):
    profile = env.home / "profiles" / "vyro"
    profile.mkdir(parents=True, exist_ok=True)
    connections._save(env.conn, connections.Connection(
        marketplace="vyro", status="connected", profile_dir=str(profile),
    ))
    db.kv_set(env.conn, "approval_mode:vyro", "automatic")


def counts(env):
    return {name: int(db.kv_get(env.conn, f"unseen:{cid}") or 0) for name, cid in CID.items()}


def read_market(env, market, now, scenarios):
    market.scenario = scenarios
    before = len(market.requests)
    cfg = replace(env.cfg, settings={**env.cfg.settings, "sources": list(scenarios)})
    result = scout.run(env.conn, cfg, now=now)
    assert len(market.requests) > before, scenarios
    return result


@seed(440)
@PROPERTY
@example([("clipster", "full"), ("vyro", "full")])
@given(st.lists(st.tuples(
    st.sampled_from(MARKETPLACES), st.sampled_from((*UNCONFIRMED, "full", "seen", "partial_seen")),
), min_size=1, max_size=7))
def test_SF4a_property_marketplace_observations(make_env, tmp_path_factory, monkeypatch, observations):
    env = make_env(ACCOUNTS, home_name=tmp_path_factory.mktemp("sf4a"))
    try:
        connect_vyro(env)
        with monkeypatch.context() as patch:
            market = Marketplace(patch)
            found = read_market(env, market, MIDDAY, dict.fromkeys(MARKETPLACES, "seen"))
            assert {c.id for c in found} == set(CID.values())
            # Guaranteed boundary and reset plus generated interleavings.
            history = [(name, "full") for name in MARKETPLACES]
            history.extend((name, outcome) for name in MARKETPLACES for outcome in UNCONFIRMED)
            history.extend(observations)
            history.extend((name, "partial_seen") for name in MARKETPLACES)
            expected = dict.fromkeys(MARKETPLACES, 0)
            for index, (name, observation) in enumerate(history, start=1):
                now = MIDDAY + timedelta(hours=25 * index)
                found = read_market(env, market, now, {name: observation})
                if observation in {"seen", "partial_seen"}:
                    assert {c.id for c in found} == {CID[name]}
                    expected[name] = 0
                elif observation == "full":
                    expected[name] += 1
                assert counts(env) == expected, (name, observation)
    finally:
        env.conn.close()


@pytest.mark.parametrize("name", MARKETPLACES)
def test_SF4a_three_misses_close_work_and_sighting_restores_it(make_env, monkeypatch, name):
    env = make_env(ACCOUNTS)
    try:
        connect_vyro(env)
        market = Marketplace(monkeypatch)
        cid = CID[name]
        found = read_market(env, market, MIDDAY, {name: "seen"})
        assert [c.id for c in found] == [cid]
        env.conn.execute("UPDATE campaigns SET status='joined' WHERE id=?", (cid,))
        env.conn.commit()

        def work_ids(now):
            return {c.id for _, _, c in loop.work_order(env.conn, env.cfg, now, no_account_filter=True)}

        assert cid in work_ids(MIDDAY)
        if name == "vyro":
            path = ready_clip(env, env.home, "preexisting", cid, "instagram", 90)
            clip_id = str(env.seed.clip_ids[str(path)])
            ready_row = db.get_clip(env.conn, clip_id)
            raw = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
            raw["source_sha256"] = ready_row.source_sha256
            env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(raw), clip_id))
            env.conn.commit()
            source = Source(campaign_id=cid, path=str(path), sha256=ready_row.source_sha256)
            current = db.get_campaign(env.conn, cid)
            assert [str(c.id) for c in clip.run(env.conn, env.cfg, source, current)] == [clip_id]
            pending = env.cfg.sources_dir / "next-episode.mp4"
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_bytes(path.read_bytes())
            fresh = Source(campaign_id=cid, path=str(pending), sha256="f" * 64)
            env.conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES(?,?,?,?)",
                (fresh.sha256, cid, fresh.path, MIDDAY.isoformat()),
            )
            env.conn.commit()

        for miss in range(1, 4):
            now = MIDDAY + timedelta(days=miss)
            assert read_market(env, market, now, {name: "full"}) == []
            assert counts(env)[name] == miss
            assert (cid in work_ids(now)) is (miss < 3)

        if name == "vyro":
            work_dir = env.cfg.clip_jobs_dir / fresh.sha256[:16]
            try:
                rendered = clip.run(env.conn, env.cfg, fresh, current)
            finally:
                assert not work_dir.exists(), "An absent campaign started a new clip job"
            assert rendered == []
            post = loop.post_stage(env.conn, env.cfg, now=now, account_id="ig_sf4", dry_run=True)
            assert [(entry["action"], str(entry.get("clip"))) for entry in post] == [("would_post", clip_id)]
            assert env.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]
            assert env.rows("SELECT id FROM posts") == []

        campaignstatus.record(env.conn, cid, campaignstatus.Reading(True, "Accepting submissions", now))
        assert cid in work_ids(now)
        read_market(env, market, now + timedelta(hours=25), {name: "seen"})
        assert counts(env)[name] == 0
        assert cid in work_ids(now + timedelta(hours=25))
    finally:
        env.conn.close()


def test_SF4a_clipster_client_trip_during_the_read_cannot_count_as_an_absence(make_env, monkeypatch):
    env = make_env(ACCOUNTS)
    try:
        market = Marketplace(monkeypatch)
        assert [c.id for c in read_market(env, market, MIDDAY, {"clipster": "seen"})] == [CID["clipster"]]
        now = MIDDAY + timedelta(hours=25)
        read_market(env, market, now, {"clipster": "detail_tripped"})
        assert clipster.PUBLIC_API_DETAIL_URL.format(uuid="different-campaign") in market.requests
        assert counts(env)["clipster"] == 0
    finally:
        env.conn.close()


def manual_scout(env, market, capsys, name, outcome):
    market.scenario = {name: outcome}
    before = len(market.requests)
    assert cli.main(["--home", str(env.home), "scout", "--sources", name]) == 0
    assert capsys.readouterr().out.startswith("scouted ")
    assert len(market.requests) > before


@seed(441)
@PROPERTY
@example("vyro", "partial_seen", True)
@example("clipster", "full", False)
@example("clipster", "empty", True)
@given(st.sampled_from(MARKETPLACES), st.sampled_from((*UNCONFIRMED, "full", "seen", "partial_seen")),
       st.booleans())
def test_SF4b_property_manual_schedule_needs_evidence(make_env, tmp_path_factory, monkeypatch, capsys,
                                                      name, outcome, earlier_success):
    env = make_env(ACCOUNTS, home_name=tmp_path_factory.mktemp("sf4b"))
    try:
        connect_vyro(env)
        prior = "2024-05-01T12:00:00+00:00" if earlier_success else None
        if prior:
            db.kv_set(env.conn, "last:scout", prior)
        with monkeypatch.context() as patch:
            market = Marketplace(patch)
            start = datetime.now(timezone.utc)
            manual_scout(env, market, capsys, name, outcome)
            last = db.kv_get(env.conn, "last:scout")
            if outcome in {"full", "seen", "partial_seen"}:
                assert last is not None
                assert start.replace(microsecond=0) <= datetime.fromisoformat(last) <= datetime.now(timezone.utc)
            else:
                assert last == prior
    finally:
        env.conn.close()


def test_SF4b_confirmed_empty_cli_read_stamps_schedule_and_failed_read_preserves_it(make_env, monkeypatch, capsys):
    env = make_env(ACCOUNTS)
    try:
        market = Marketplace(monkeypatch)
        manual_scout(env, market, capsys, "clipster", "empty")
        assert db.kv_get(env.conn, "last:scout") is None
        manual_scout(env, market, capsys, "clipster", "full")
        stamp = db.kv_get(env.conn, "last:scout")
        assert stamp is not None
        assert not loop.due(env.conn, "scout", env.cfg.scout_every_h, datetime.now(timezone.utc))
        manual_scout(env, market, capsys, "clipster", "failed")
        assert db.kv_get(env.conn, "last:scout") == stamp
    finally:
        env.conn.close()
