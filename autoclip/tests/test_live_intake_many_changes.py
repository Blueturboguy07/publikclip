"""Tests for state changes at bad moments: external DB writes, clock step-backs,
and process restarts (LI1 to LI5).

Covers:
- Another connection to the same SQLite database marking a campaign paused, ended,
  not joined (gated / new / done), or changing its stored reading between clip choice
  and publish click at 0, 5, 14, 15, and 16 seconds after the last look, and between
  two checks.
- Live campaign page closing between clip choice and publish click at 0, 5, 14,
  15, and 16 seconds.
- Clock moving backward slightly between checks and between choice and publish.
- Process stopping and starting again (both DB/config reconnect and real Python
  subprocess stop-and-start).
- Liveness: nothing stays stuck after a campaign opens again.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import campaignstatus as cs
from autoclip import config, db, loop
from autoclip.submit import window as windowmod
from conftest import Env, Seeder, iso, make_campaign
from live_intake_kit import (
    CID_A,
    CID_B,
    FAR_END,
    NOW,
    CampaignPageServer,
    LiveIntakeWorld,
    RecordingPoliteClient,
    install_loopback_only_guards,
)
from loopclock import FakeClock
from loopkit import pick_campaign
from selfimprovekit import _RealPopen, needs_you_text
from test_live_intake_many_orders import (
    MultiCampaignBrowser,
    _insert_published_post,
    _sub_row,
    nine_accounts,
)

SCRIPTS_CAMPAIGN_STATUS = True

UTC = timezone.utc


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    return install_loopback_only_guards(monkeypatch)



_OPEN_CLIENTS: list[RecordingPoliteClient] = []


def _new_client(port: int) -> RecordingPoliteClient:
    c = RecordingPoliteClient(server_port=port)
    _OPEN_CLIENTS.append(c)
    return c


@pytest.fixture(autouse=True)
def _close_clients():
    yield
    while _OPEN_CLIENTS:
        try:
            _OPEN_CLIENTS.pop().close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def shared_server():
    srv = CampaignPageServer(FakeClock(NOW)).start()
    try:
        yield srv
    finally:
        if srv._httpd is not None:
            srv._httpd.server_close()
            srv._httpd = None


def _reset_server(server: CampaignPageServer, clock: FakeClock) -> None:
    server.clock = clock
    with server._lock:
        server._routes.clear()
        server.hits.clear()


def _apply_external_mutation(cfg, cid: str, mutation: str, now: datetime) -> None:
    """Mutate campaign store state from a brand-new SQLite connection to the same DB."""
    other = db.connect(cfg)
    try:
        if mutation == "paused_flag":
            # Strictly after any reading taken at `now` (avoids the PZ3 ruling-4 exact-timestamp tie).
            db.set_paused_flag(other, cid, "paused on join", now=now + timedelta(milliseconds=1))
        elif mutation == "campaign_status_paused":
            other.execute("UPDATE campaigns SET status='paused' WHERE id=?", (cid,))
            other.commit()
        elif mutation == "ended_past":
            row = other.execute("SELECT json FROM campaigns WHERE id=?", (cid,)).fetchone()
            assert row is not None
            payload = json.loads(row["json"])
            payload["ends_at"] = iso(now - timedelta(minutes=5))
            other.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps(payload), cid))
            other.commit()
        elif mutation == "not_joined_new":
            other.execute("UPDATE campaigns SET status='new' WHERE id=?", (cid,))
            other.commit()
        elif mutation == "not_joined_gated":
            other.execute("UPDATE campaigns SET status='gated' WHERE id=?", (cid,))
            other.commit()
        elif mutation == "not_joined_done":
            other.execute("UPDATE campaigns SET status='done' WHERE id=?", (cid,))
            other.commit()
        elif mutation == "stored_reading_closed":
            cs.record(
                other,
                cid,
                cs.Reading(
                    accepting=False,
                    reason="Not accepting submissions (external scout)",
                    ts=now,
                ),
            )
        else:
            raise ValueError(f"unknown mutation: {mutation}")
    finally:
        other.close()


def _reopen_external(cfg, cid: str, now: datetime) -> None:
    """Restore an open, joined, non-ended, accepting campaign from another DB connection."""
    other = db.connect(cfg)
    try:
        other.execute("DELETE FROM kv WHERE key=?", (f"paused:{cid}",))
        row = other.execute("SELECT json FROM campaigns WHERE id=?", (cid,)).fetchone()
        assert row is not None
        payload = json.loads(row["json"])
        payload["ends_at"] = FAR_END
        payload["status"] = "joined"
        other.execute(
            "UPDATE campaigns SET status='joined', json=? WHERE id=?",
            (json.dumps(payload), cid),
        )
        other.commit()
        cs.record(
            other,
            cid,
            cs.Reading(accepting=True, reason="Accepting submissions", ts=now),
        )
    finally:
        other.close()


@pytest.mark.parametrize("delay_s", [0, 5, 14, 15, 16])
@pytest.mark.parametrize(
    "mutation",
    [
        "paused_flag",
        "campaign_status_paused",
        "ended_past",
        "not_joined_new",
        "not_joined_gated",
        "not_joined_done",
        "stored_reading_closed",
    ],
)
def test_external_db_change_between_choice_and_publish_all_delays(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, delay_s, mutation
):
    """Nothing is published into a campaign that anything in the store says is closed,
    even when written by another SQLite connection 0, 5, 14, 15, or 16 seconds after
    the last look (between clip choice and the publish click). Once reopened in the store,
    nothing stays stuck."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Campaign A", 9.0)
    shared_server.set_open(CID_A)
    clip_a = world.clip(CID_A, "clip-a", score=90.0, platform="instagram")

    world.upload_duration_s = float(delay_s)

    def _mutate_during_upload() -> None:
        _apply_external_mutation(env.cfg, CID_A, mutation, clock.now())

    world.before_publish_hook = _mutate_during_upload

    world.post_stage("ig1")

    # Safety: NOTHING published into CID_A, clip stays ready, no failure or posting attempt charged.
    assert world.publish_clicks == [], (
        f"Published into closed campaign (mutation={mutation}, delay_s={delay_s})"
    )
    assert world.posted_campaigns() == []
    assert world.clip_status(clip_a) == "ready"
    snap = world.failure_snapshot()
    assert snap["fix_signatures"] == []
    assert snap["account_events"] == []
    kv_map = dict(snap["kv"])
    assert kv_map.get("consec_fail:ig1", "0") == "0"
    assert int(kv_map.get(f"post_attempts:{clip_a}:ig1", "0")) == 0

    # Liveness: reopen in store via another connection -> nothing stays stuck!
    world.before_publish_hook = None
    world.upload_duration_s = 0.0
    clock.advance(timedelta(seconds=5))
    _reopen_external(env.cfg, CID_A, clock.now())

    res = world.post_stage("ig1")
    assert res.get("status") == "published", (
        f"Campaign stayed stuck after reopening (mutation={mutation}, delay_s={delay_s}): {res}"
    )
    assert len(world.publish_clicks) == 1
    assert world.posted_campaigns() == [CID_A]


@pytest.mark.parametrize("delay_s", [0, 5, 14, 15, 16])
def test_live_page_closes_between_choice_and_publish_exact_delays(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, delay_s
):
    """LI1 15-second freshness window at 0, 5, 14, 15, and 16 seconds between selection and publish:
    - At 16s (> 15s), the uploader MUST re-read the page, see closed, abort before publish,
      leave clip ready with zero failures, and fall through to Campaign B in the same pass.
    - At <= 15s, any publish click must have a newest accepting observation <= 15s old and not future."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Primary A", 9.0)
    world.campaign(CID_B, "Fallback B", 5.0)
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    clip_a = world.clip(CID_A, "clip-a", score=90.0, platform="youtube")
    world.clip(CID_B, "clip-b", score=50.0, platform="youtube")

    world.upload_duration_s = float(delay_s)

    def _close_live_page() -> None:
        shared_server.set_closed(CID_A, status_line="Currently not accepting submissions")

    world.before_publish_hook = _close_live_page

    res = world.post_stage("yt1")
    assert res.get("status") == "published"

    if delay_s == 16:
        # Must re-read at final check (> 15s), abort CID_A, record pause, and publish CID_B instead.
        assert len(shared_server.hits_for(CID_A)) >= 2
        assert world.posted_campaigns() == [CID_B]
        assert world.clip_status(clip_a) == "ready"
        latest_a = cs.latest(env.conn, CID_A)
        assert latest_a is not None and latest_a.accepting is False
        snap = world.failure_snapshot()
        assert snap["fix_signatures"] == []
        assert int(dict(snap["kv"]).get(f"post_attempts:{clip_a}:yt1", "0")) == 0
    else:
        assert len(world.publish_clicks) == 1
        click = world.publish_clicks[0]
        if world.posted_campaigns() == [CID_A]:
            latest_a = cs.latest(env.conn, CID_A)
            assert latest_a is not None and latest_a.accepting is True
            age_s = (click.ts - latest_a.ts).total_seconds()
            assert 0.0 <= age_s <= 15.0


@pytest.mark.parametrize(
    "mutation",
    [
        "paused_flag",
        "campaign_status_paused",
        "ended_past",
        "not_joined_new",
        "not_joined_gated",
        "not_joined_done",
        "stored_reading_closed",
    ],
)
def test_external_db_change_between_two_post_checks_and_recovery(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, mutation
):
    """External DB change between two checks holds Campaign A (falling through to B),
    and reopening restores posting on the very next pass."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Primary A", 9.0)
    world.campaign(CID_B, "Fallback B", 5.0)
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    clip_a = world.clip(CID_A, "clip-a", score=90.0, platform="tiktok")
    world.clip(CID_B, "clip-b", score=50.0, platform="tiktok")

    # Check 1: store and live page both say open.
    with cs.use_client(client):
        assert cs.check_posting_intake(env.conn, env.cfg, db.get_campaign(env.conn, CID_A), clock.now()) is None

    # Between check 1 and post_stage, another DB connection closes CID_A in the store.
    clock.advance(timedelta(seconds=5))
    _apply_external_mutation(env.cfg, CID_A, mutation, clock.now())

    # Pass 1: must NOT publish into CID_A; falls through to CID_B on tt1.
    r1 = world.post_stage("tt1")
    assert r1.get("status") == "published"
    assert world.posted_campaigns() == [CID_B]
    assert world.clip_status(clip_a) == "ready"

    # Reopen CID_A via another DB connection and advance past machine-wide post gap.
    clock.advance(timedelta(minutes=20))
    _reopen_external(env.cfg, CID_A, clock.now())

    # Pass 2 on tt2: CID_A publishes cleanly (nothing stays stuck).
    r2 = world.post_stage("tt2")
    assert r2.get("status") == "published", f"CID_A stayed stuck after reopen ({mutation}): {r2}"
    assert world.posted_campaigns()[-1] == CID_A


def test_external_db_change_between_two_submit_checks(make_env, monkeypatch):
    """Between two submit_stage checks:
    1) Another connection inserts an existing submitted row -> second pass suppresses confirm (LI5).
    2) A sibling waiting post sees reopened page at t + 3m -> submits and clears hold (LI4)."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)

    c1 = make_campaign(
        id=CID_A,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_A}",
        title="Submit A",
        platforms=["instagram", "youtube"],
        ends_at=FAR_END,
    )
    c2 = make_campaign(
        id=CID_B,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_B}",
        title="Submit B",
        platforms=["instagram", "youtube"],
        ends_at=FAR_END,
    )
    pick_campaign(env, c1, status="joined")
    pick_campaign(env, c2, status="joined")
    browser.set_url(c1.url, text="Currently not accepting submissions", button=False)
    browser.set_url(c2.url, text="Currently not accepting submissions", button=False)

    p1 = _insert_published_post(
        env,
        account_id="ig1",
        platform="instagram",
        campaign_id=CID_A,
        posted_at=NOW - timedelta(minutes=5),
        token="EXTSUB1",
    )
    p2 = _insert_published_post(
        env,
        account_id="yt1",
        platform="youtube",
        campaign_id=CID_B,
        posted_at=NOW - timedelta(minutes=6),
        token="EXTSUB2",
    )

    # Pass 1: both closed, both set t + 3m holds.
    for _ in range(3):
        if not loop.submit_stage(env.conn, env.cfg, now=clock.now()):
            break
    assert windowmod.intake_hold(env.conn, p1)[0] == NOW + timedelta(minutes=3)
    assert windowmod.intake_hold(env.conn, p2)[0] == NOW + timedelta(minutes=3)

    # Another connection inserts a submitted row for p1 before Pass 2.
    other = db.connect(env.cfg)
    try:
        db.insert_submission(
            other,
            post_id=p1,
            campaign_id=CID_A,
            status="submitted",
            marketplace_ref="external-worker-ref",
        )
    finally:
        other.close()

    # Advance 3 minutes, both pages reopen.
    clock.advance(timedelta(minutes=3))
    browser.set_url(c1.url, text="Submitted", button=True)
    browser.set_url(c2.url, text="Submitted", button=True)
    browser.clicks.clear()

    loop.submit_stage(env.conn, env.cfg, now=clock.now())

    # p1 MUST NOT be confirmed again; its external submission row stays untouched (LI5).
    assert browser.confirm_clicks_for(c1.url) == []
    assert env.conn.execute("SELECT COUNT(*) FROM submissions WHERE post_id=?", (p1,)).fetchone()[0] == 1
    assert _sub_row(env.conn, p1)["marketplace_ref"] == "external-worker-ref"

    # p2 submits cleanly and clears its hold (LI4).
    assert _sub_row(env.conn, p2)["status"] == "submitted"
    assert windowmod.intake_hold(env.conn, p2) is None


@pytest.mark.parametrize("step_back_s", [1, 5, 30])
@pytest.mark.parametrize("page_closes", [True, False])
def test_clock_moves_back_between_choice_and_publish(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, step_back_s, page_closes
):
    """LI1: an observation from the future (after clock steps backward) cannot be used
    at the final publish check; the uploader must read the page again."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Clock A", 9.0)
    shared_server.set_open(CID_A)
    clip_a = world.clip(CID_A, "clip-clock", score=90.0, platform="instagram")

    def _step_clock_back() -> None:
        clock.set(NOW - timedelta(seconds=step_back_s))
        if page_closes:
            shared_server.set_closed(CID_A, status_line="Submissions closed")

    world.before_publish_hook = _step_clock_back
    world.post_stage("ig1")

    assert len(shared_server.hits_for(CID_A)) >= 2, (
        f"Expected re-read after clock moved back {step_back_s}s, hits={shared_server.hits_for(CID_A)}"
    )

    if page_closes:
        assert world.publish_clicks == []
        assert world.posted_campaigns() == []
        assert world.clip_status(clip_a) == "ready"
        latest = cs.latest(env.conn, CID_A)
        assert latest is not None and latest.accepting is False
    else:
        assert len(world.publish_clicks) == 1
        click = world.publish_clicks[0]
        latest = cs.latest(env.conn, CID_A)
        assert latest is not None and latest.accepting is True
        assert latest.ts <= click.ts


def test_clock_moves_back_during_outage_backoff_and_intake_wait(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server
):
    """Clock moving back a little must never trap LI2 outage backoff."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    # Establish ig1 pacing slot at NOW, then trigger an LI2 outage at f = NOW + 20m.
    world.campaign(CID_A, "Outage Clock A", 9.0)
    shared_server.set_http_error(CID_A, code=503)
    clip_a = world.clip(CID_A, "outage-clip", score=90.0, platform="instagram")
    world.post_stage("ig1")

    t_outage = NOW + timedelta(minutes=20)
    clock.set(t_outage)
    world.post_stage("ig1")
    assert world.publish_clicks == []
    assert world.clip_status(clip_a) == "ready"
    hits_after_outage = len(shared_server.hits_for(CID_A))
    assert hits_after_outage == 2

    # Step clock back 2 minutes before f (now - f = -2m < 0) and reopen server.
    # LI2: backoff applies ONLY when 0 <= now - f < 15 minutes.
    shared_server.set_open(CID_A)
    clock.set(t_outage - timedelta(minutes=2))
    res = world.post_stage("ig1")
    assert len(shared_server.hits_for(CID_A)) > hits_after_outage, (
        "Outage backoff held even when clock stepped back before failure instant f (now - f < 0)"
    )
    assert res.get("status") == "published"
    assert world.posted_campaigns() == [CID_A]



def test_clock_moves_back_during_intake_wait_li4(make_env, monkeypatch):
    """LI4 intake wait with a small backward clock jump still waits until next_check
    and submits cleanly once reopened."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)
    c_b = make_campaign(
        id=CID_B,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_B}",
        title="Intake Clock B",
        platforms=["youtube"],
        ends_at=FAR_END,
    )
    pick_campaign(env, c_b, status="joined")
    browser.set_url(c_b.url, text="Currently not accepting submissions", button=False)
    p_wait = _insert_published_post(
        env,
        account_id="yt1",
        platform="youtube",
        campaign_id=CID_B,
        posted_at=NOW - timedelta(minutes=10),
        token="CLKWAIT1",
    )
    env.conn.execute("DELETE FROM kv WHERE key='last:submit'")
    env.conn.commit()
    loop.submit_stage(env.conn, env.cfg, now=clock.now(), post_id=p_wait)
    assert windowmod.intake_hold(env.conn, p_wait)[0] == NOW + timedelta(minutes=3)

    clock.set(NOW - timedelta(seconds=30))
    browser.set_url(c_b.url, text="Submitted", button=True)
    assert loop.submit_stage(env.conn, env.cfg, now=clock.now(), post_id=p_wait) == []
    assert _sub_row(env.conn, p_wait) is None

    clock.set(NOW + timedelta(minutes=3))
    loop.submit_stage(env.conn, env.cfg, now=clock.now(), post_id=p_wait)
    assert _sub_row(env.conn, p_wait)["status"] == "submitted"
    assert windowmod.intake_hold(env.conn, p_wait) is None


def test_restart_reconnect_preserves_holds_and_recovers_after_reopen(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server
):
    """Closing the DB connection, reloading config, and replacing the HTTP client
    preserves outage backoff + notice dedup, confirmed pause, and intake holds,
    and recovers cleanly once campaigns reopen."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    env = make_env(accounts=nine_accounts(NOW))
    marketplace_page("Submitted")

    def _fresh_world(cur_env: Env) -> LiveIntakeWorld:
        c = _new_client(shared_server.port)
        return LiveIntakeWorld(cur_env, tmp_path, shared_server, clock, c, monkeypatch)

    def _restart(cur_env: Env) -> tuple[Env, LiveIntakeWorld]:
        world.client.close()
        cur_env.conn.close()
        cfg2 = config.load()
        conn2 = db.connect(cfg2)
        env2 = Env(home=cur_env.home, cfg=cfg2, conn=conn2, seed=Seeder(conn2))
        return env2, _fresh_world(env2)

    world = _fresh_world(env)
    world.campaign(CID_A, "Restart Outage A", 9.0)
    world.campaign(CID_B, "Restart Pause B", 8.0)
    shared_server.set_http_error(CID_A, code=503)
    shared_server.set_closed(CID_B, status_line="Not accepting submissions")
    clip_a = world.clip(CID_A, "ra", score=90.0, platform="instagram")
    clip_b = world.clip(CID_B, "rb", score=80.0, platform="youtube")

    # Pass 1 before restart: CID_A gets 503 outage (f = NOW), CID_B gets confirmed pause.
    world.post_stage("ig1")
    world.post_stage("yt1")
    assert world.publish_clicks == []
    assert world.clip_status(clip_a) == "ready"
    assert world.clip_status(clip_b) == "ready"
    hits_a_1 = len(shared_server.hits_for(CID_A))
    notices_1 = needs_you_text(env.cfg)

    # RESTART #1 at +5 minutes: both holds must survive!
    clock.advance(timedelta(minutes=5))
    env, world = _restart(env)
    world.post_stage("ig1")
    world.post_stage("yt1")
    assert world.publish_clicks == []
    assert len(shared_server.hits_for(CID_A)) == hits_a_1
    assert needs_you_text(env.cfg) == notices_1

    # RESTART #2 at +15 minutes total: both servers open, CID_B receives normal refresh.
    clock.advance(timedelta(minutes=10))
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    _reopen_external(env.cfg, CID_B, clock.now())
    env, world = _restart(env)

    r_a = world.post_stage("ig1")
    assert r_a.get("status") == "published"
    assert world.posted_campaigns()[-1] == CID_A

    # Advance past machine-wide post gap and restart again: CID_B publishes cleanly!
    clock.advance(timedelta(minutes=20))
    env, world = _restart(env)
    r_b = world.post_stage("yt1")
    assert r_b.get("status") == "published"
    assert world.posted_campaigns()[-1] == CID_B
    env.conn.close()


def test_real_subprocess_restart_preserves_holds_and_recovers(make_env, shared_server):
    """Real process stop-and-start: a child Python process writes an outage backoff,
    a confirmed pause, and an intake wait to SQLite and exits; fresh child processes
    read the same AUTOCLIP_HOME, enforce all holds with zero in-memory state, and
    recover cleanly once reopened."""
    env = make_env(accounts=nine_accounts(NOW))
    c_a = make_campaign(
        id=CID_A,
        source="contentrewards",
        url=f"https://www.contentrewards.com/c/campaigns/{CID_A}",
        title="Subproc A",
        platforms=["instagram"],
        ends_at=FAR_END,
    )
    c_b = make_campaign(
        id=CID_B,
        source="contentrewards",
        url=f"https://www.contentrewards.com/c/campaigns/{CID_B}",
        title="Subproc B",
        platforms=["youtube"],
        ends_at=FAR_END,
    )
    pick_campaign(env, c_a, status="joined")
    pick_campaign(env, c_b, status="joined")
    pid = _insert_published_post(
        env,
        account_id="ig1",
        platform="instagram",
        campaign_id=CID_B,
        posted_at=NOW - timedelta(minutes=10),
        token="SUBPROC1",
    )
    env.conn.close()

    shared_server.set_http_error(CID_A, code=503)
    shared_server.set_closed(CID_B, status_line="Not accepting submissions")
    with shared_server._lock:
        shared_server.hits.clear()

    repo_root = Path(__file__).resolve().parents[1]
    child_env = dict(os.environ)
    child_env["AUTOCLIP_HOME"] = str(env.home)
    child_env["PYTHONPATH"] = f"{repo_root / 'src'}:{repo_root / 'tests'}"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"

    def _run_child(code: str) -> dict[str, Any]:
        proc = _RealPopen(
            [sys.executable, "-c", code],
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"child failed (rc={proc.returncode}):\nSTDOUT:{out}\nSTDERR:{err}"
        return json.loads(out.strip().splitlines()[-1])

    # Process 1: observe 503 outage on CID_A, confirmed pause on CID_B, and set intake hold on pid; then EXIT.
    p1 = _run_child(
        f"""
import json
from datetime import datetime
from autoclip import campaignstatus as cs, config, db
from autoclip.submit import window as windowmod
from live_intake_kit import RecordingPoliteClient

cfg = config.load()
conn = db.connect(cfg)
now = datetime.fromisoformat({NOW.isoformat()!r})
client = RecordingPoliteClient(server_port={shared_server.port})
with cs.use_client(client):
    hold_a = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_A!r}), now)
    hold_b = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_B!r}), now)
post_row = dict(conn.execute("SELECT * FROM posts WHERE id=?", ({pid},)).fetchone())
windowmod.note_intake_hold(conn, post_row, "Not accepting submissions", now)
h = windowmod.intake_hold(conn, {pid})
conn.close()
print(json.dumps({{"hold_a": hold_a, "hold_b": hold_b, "next_check": h[0].isoformat() if h else None}}))
"""
    )
    assert p1["hold_a"] is not None
    assert p1["hold_b"] is not None
    assert p1["next_check"] == (NOW + timedelta(minutes=3)).isoformat()
    hits_a_after_p1 = len(shared_server.hits_for(CID_A))
    assert hits_a_after_p1 == 1

    # Process 2 (fresh OS process, +5 min): outage holds WITHOUT hitting HTTP server,
    # pause still holds, and intake hold is still active in SQLite.
    t_plus_5 = (NOW + timedelta(minutes=5)).isoformat()
    p2 = _run_child(
        f"""
import json
from datetime import datetime
from autoclip import campaignstatus as cs, config, db
from autoclip.submit import window as windowmod
from live_intake_kit import RecordingPoliteClient

cfg = config.load()
conn = db.connect(cfg)
now = datetime.fromisoformat({t_plus_5!r})
client = RecordingPoliteClient(server_port={shared_server.port})
with cs.use_client(client):
    hold_a = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_A!r}), now)
    hold_b = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_B!r}), now)
h_post = windowmod.intake_hold(conn, {pid})
conn.close()
print(json.dumps({{"hold_a": hold_a, "hold_b": hold_b, "hold_post": h_post[0].isoformat() if h_post else None}}))
"""
    )
    assert p2["hold_a"] is not None
    assert p2["hold_b"] is not None
    assert p2["hold_post"] == (NOW + timedelta(minutes=3)).isoformat()
    assert len(shared_server.hits_for(CID_A)) == hits_a_after_p1

    # Process 3 (fresh OS process, +15 min, both campaigns reopen): recovery succeeds with nothing stuck!
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    t_plus_15 = (NOW + timedelta(minutes=15)).isoformat()
    p3 = _run_child(
        f"""
import json
from datetime import datetime
from autoclip import campaignstatus as cs, config, db
from autoclip.submit import window as windowmod
from live_intake_kit import RecordingPoliteClient

cfg = config.load()
conn = db.connect(cfg)
now = datetime.fromisoformat({t_plus_15!r})
cs.record(conn, {CID_B!r}, cs.Reading(accepting=True, reason="Accepting submissions", ts=now))
client = RecordingPoliteClient(server_port={shared_server.port})
with cs.use_client(client):
    hold_a = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_A!r}), now)
    hold_b = cs.check_posting_intake(conn, cfg, db.get_campaign(conn, {CID_B!r}), now)
windowmod.clear_intake_hold(conn, {pid})
h_post = windowmod.intake_hold(conn, {pid})
conn.close()
print(json.dumps({{"hold_a": hold_a, "hold_b": hold_b, "hold_post": h_post}}))
"""
    )
    assert p3["hold_a"] is None
    assert p3["hold_b"] is None
    assert p3["hold_post"] is None
    assert len(shared_server.hits_for(CID_A)) == hits_a_after_p1 + 1


def test_successful_refresh_clears_outage_backoff_before_15m(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server
):
    """LI2: a successful read (via refresh_joined or another connection) during the
    15-minute outage backoff clears the unreachable marker immediately so posting
    resumes without waiting the remaining 15 minutes."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Outage Refresh A", 9.0)
    shared_server.set_http_error(CID_A, code=503)
    clip_a = world.clip(CID_A, "refresh-clip", score=90.0, platform="instagram")

    # Pass 1 at NOW: 503 sets 15-minute outage backoff.
    world.post_stage("ig1")
    assert world.publish_clicks == []
    assert world.clip_status(clip_a) == "ready"
    hits_1 = len(shared_server.hits_for(CID_A))
    assert hits_1 == 1

    # At NOW + 5m (inside 15m backoff), server recovers and refresh_joined reads it cleanly.
    clock.advance(timedelta(minutes=5))
    shared_server.set_open(CID_A)
    counts = cs.refresh_joined(env.conn, env.cfg, now=clock.now(), client=client)
    assert counts["read"] == 1 and counts["failed"] == 0

    # At NOW + 6m (still inside the original 15m window!), post_stage MUST publish immediately.
    clock.advance(timedelta(minutes=1))
    res = world.post_stage("ig1")
    assert res.get("status") == "published", (
        f"Stale outage marker kept campaign blocked after successful refresh: {res}"
    )
    assert world.posted_campaigns() == [CID_A]
