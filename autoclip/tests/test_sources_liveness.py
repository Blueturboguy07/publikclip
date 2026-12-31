"""SF4: the marketplace and both status views agree on which campaigns can earn."""
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import campaignstatus, db, marketplace_api
from loopclock import FakeClock
from loopkit import neutralize_stages
from test_remote import Desk
from test_remote_visibility import NOW, World, world

SOURCES = ("contentrewards", "clipster", "vyro")


def add_campaign(world, cid, *, source, joined, unseen, reading, end, paused, worked):
    conn = world.env.conn
    world.podcast(cid, f"Podcast {cid}", source=source, status="joined" if joined else "open",
                  ends_at=(NOW + timedelta(seconds=end)).isoformat())
    if unseen:
        db.kv_set(conn, f"unseen:{cid}", unseen)
    if reading is not None:
        campaignstatus.record(conn, cid, campaignstatus.Reading(
            accepting=True, reason="Accepting submissions", ts=NOW - timedelta(seconds=reading)))
    if paused:
        db.set_paused_flag(conn, cid, "Paused by the marketplace", NOW)
    if worked:
        return str(world.clip(cid, "candidate"))
    return None


def views(world):
    status = world.tick(now=NOW)
    active = marketplace_api.list_campaigns(world.env.conn, world.env.cfg, include_closed=False)
    return (
        status["sources"],
        {row["id"]: row for row in status["campaigns"]},
        {str(row["clip_id"]): row for row in status["stored_clips"]},
        {row["id"] for row in active["campaigns"]},
        active["counts"],
    )


@pytest.mark.parametrize(("unseen", "reading", "end", "paused", "live"), [
    (2, None, 86400, False, True),
    (3, None, 86400, False, False),
    (4, None, 86400, False, False),
    (3, 43199, 86400, False, True),
    (3, 43200, 86400, False, True),
    (3, 43201, 86400, False, False),
    (0, None, -1, False, False),
    (0, None, 0, False, True),
    (0, None, 1, False, True),
    (0, None, 86400, True, False),
])
def test_sf4_boundary_agreement(world, monkeypatch, unseen, reading, end, paused, live):
    FakeClock(NOW).install(monkeypatch)
    clip = add_campaign(world, "cr-joined", source="contentrewards", joined=True, unseen=unseen,
                        reading=reading, end=end, paused=paused, worked=True)
    add_campaign(world, "clipster-control", source="clipster", joined=False, unseen=0, reading=None,
                 end=86400, paused=False, worked=False)
    sources, cards, clips, active, counts = views(world)
    assert sources["contentrewards"]["live"] == int(live), f"SF4: source live count for unseen={unseen}, reading={reading}, end={end}, paused={paused}"
    assert sources["contentrewards"]["joined"] == int(live), "SF4: source joined count"
    assert active == ({"clipster-control", "cr-joined"} if live else {"clipster-control"}), "SF4: active campaign list"
    assert (counts["total"], counts["contentrewards"], counts["clipster"]) == (1 + int(live), int(live), 1)
    card = cards["cr-joined"]
    paused_only = paused and unseen < 3 and end >= 0
    expected_card = ("joined", False) if (live or paused_only) else ("done", True)
    assert (card["status"], card["closed"]) == expected_card, (
        "SF4 and AD12: a campaign not live only because of its paused flag keeps status and closed=False"
    )
    expected_paused = True if paused else (False if reading is not None else None)
    assert card["paused"] is expected_paused, "AD12: paused flag matches stored reading or join-time paused flag"
    assert clips[clip]["state"] == ("ready" if live else "blocked"), "SF4: desktop clip state"


@seed(4104)
@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.tuples(st.integers(2, 4), st.integers(-2, 2), st.booleans()), min_size=3, max_size=3),
       st.permutations((0, 1, 2)))
def test_sf4_active_set_property(make_env, tmp_path, monkeypatch, specs, order):
    with monkeypatch.context() as patch:
        FakeClock(NOW).install(patch)
        neutralize_stages(patch)
        area = Path(mkdtemp(prefix="sf4-", dir=tmp_path))
        env = make_env(home_name=area.name)
        generated = World(env, Desk(env, area, patch), area)
        try:
            expected = set()
            for i in order:
                source = SOURCES[i]
                unseen, end, joined = specs[i]
                cid = f"{source}-batch"
                add_campaign(generated, cid, source=source, joined=joined, unseen=unseen,
                             reading=None, end=end, paused=False, worked=False)
                if unseen < 3 and end >= 0:  # SF4: visible and end instant has not passed.
                    expected.add(cid)
            sources, cards, _clips, active, market_counts = views(generated)
            assert active == expected, "SF4: marketplace list is the live set"
            assert market_counts["total"] == len(expected), "SF4: marketplace total counts live campaigns"
            for i, source in enumerate(SOURCES):
                cid = f"{source}-batch"
                live, joined = cid in expected, specs[i][2]
                assert market_counts[source] == int(live), "SF4: marketplace count by source"
                counts = sources.get(source, {"live": 0, "joined": 0})
                assert (counts["live"], counts["joined"]) == (int(live), int(live and joined)), "SF4: per-source totals"
                if joined:
                    assert cid in cards, f"SF4 and AD25: joined campaign {cid} missing from status"
                    assert cards[cid]["closed"] is not live
                elif not live:
                    assert cid not in cards, "SF4: exclude unworked dead campaigns from the live list"
        finally:
            env.conn.close()


def test_sf4_unseen_campaign_drops_from_counts_and_stays_visible_when_worked(world, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    add_campaign(world, "cr-joined", source="contentrewards", joined=True, unseen=3,
                 reading=None, end=86400, paused=False, worked=True)
    sources, cards, _clips, active, counts = views(world)
    assert (sources["contentrewards"]["live"], sources["contentrewards"]["joined"]) == (0, 0), (
        "SF4: three misses without a fresh accepting reading drop both counts"
    )
    assert not active and counts["total"] == 0
    assert cards["cr-joined"]["status"] == "done" and cards["cr-joined"]["closed"] is True
