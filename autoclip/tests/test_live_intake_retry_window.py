"""Bounded submit retries, 30-minute deadline, posting gate, and expiry notice (rules LI4 and LI5).

Uses the real loop.post_stage, loop.submit_stage, submit.submit, submit.contentrewards.submit_post,
submit.window, and campaignstatus.read_public against a local HTTP server and movable FakeClock.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import conftest
from autoclip import campaignstatus as cs
from autoclip import loop
from autoclip.submit import contentrewards as cr_sub
from autoclip.submit import window as swin
from conftest import iso, make_campaign
from live_intake_kit import (
    CID_A,
    CID_B,
    IG_HANDLE,
    NOW,
    PODCASTS,
    CampaignPageServer,
    LiveIntakeWorld,
    RecordingPoliteClient,
    install_loopback_only_guards,
)
from loopclock import FakeClock
from selfimprovekit import needs_you_text

SCRIPTS_CAMPAIGN_STATUS = True
UTC = timezone.utc
POST_URL_1 = "https://www.instagram.com/reel/LI4REEL001/"
POST_URL_2 = "https://www.instagram.com/reel/LI4REEL002/"
CLOSED_REASON = "Not accepting submissions"


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Allow loopback 127.0.0.1 HTTP server only; block external network and subprocesses."""
    return install_loopback_only_guards(monkeypatch)


class RetryHarness:
    """Drives real loop.submit_stage and loop.post_stage on a movable FakeClock."""

    def __init__(self, env, clock: FakeClock, monkeypatch, marketplace_page, tmp_path) -> None:
        self.env = env
        self.clock = clock
        self.marketplace_page = marketplace_page
        self.check_times: list[tuple[datetime, int, str]] = []
        self.submitted_urls: list[str] = []

        # Activate marketplace page virtual monotonic clock once
        marketplace_page("Submitted")

        real_submit_post = cr_sub.submit_post

        def spy_submit_post(conn, cfg, *, post, campaign):
            pid = post["id"] if isinstance(post, dict) or hasattr(post, "__getitem__") else post.id
            cid = campaign.id
            self.check_times.append((self.clock.now(), int(pid), str(cid)))
            res = real_submit_post(conn, cfg, post=post, campaign=campaign)
            if res.status == "submitted":
                url = post["post_url"] if isinstance(post, dict) or hasattr(post, "__getitem__") else post.post_url
                self.submitted_urls.append(str(url))
            return res

        monkeypatch.setattr(cr_sub, "submit_post", spy_submit_post)

    def show_closed(self, text: str = CLOSED_REASON) -> None:
        conftest._PAGE.update(
            active=True,
            text=text,
            clicked=False,
            typed="",
            pressed=False,
            ticked=False,
            accepting=False,
            button=False,
        )

    def show_open(self) -> None:
        conftest._PAGE.update(
            active=True,
            text="Submitted",
            clicked=False,
            typed="",
            pressed=False,
            ticked=False,
            accepting=True,
            button=True,
        )

    def run_submit_stage(self) -> list[dict[str, Any]]:
        return loop.submit_stage(self.env.conn, self.env.cfg, now=self.clock.now())

    def sub_rows(self, post_id: int) -> list[tuple]:
        return self.env.rows(
            "SELECT status, marketplace_ref FROM submissions WHERE post_id=? ORDER BY id",
            (post_id,),
        )

    def post_row(self, post_id: int) -> tuple:
        return self.env.rows(
            "SELECT status, post_url, posted_at FROM posts WHERE id=?",
            (post_id,),
        )[0]

    def notices(self) -> list[str]:
        return [ln for ln in needs_you_text(self.env.cfg).splitlines() if ln.lstrip().startswith("- ")]

    def failure_snapshot(self) -> dict[str, Any]:
        return {
            "kv": self.env.rows(
                "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' "
                "OR key LIKE 'cooldown:%' OR key LIKE 'fail:%' "
                "OR key LIKE 'submit_fail:%' ORDER BY key"
            ),
            "fix_signatures": self.env.rows("SELECT sig FROM fix_signatures"),
            "account_events": self.env.rows(
                "SELECT account_id, kind, detail FROM account_events "
                "WHERE kind LIKE '%fail%' OR kind LIKE '%block%' OR kind LIKE '%heal%' ORDER BY ts, kind"
            ),
        }


@pytest.fixture
def rh(make_env, public, monkeypatch, marketplace_page, tmp_path):
    created = iso(NOW - timedelta(days=15))
    env = make_env([
        {"id": "ig1", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": IG_HANDLE},
        {"id": "ig2", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": "ig_live_2"},
    ])
    env.seed.campaign(make_campaign(id=CID_A, title="Alpha Campaign", url=f"https://www.contentrewards.example/c/{CID_A}"))
    env.seed.campaign(make_campaign(id=CID_B, title="Beta Campaign", url=f"https://www.contentrewards.example/c/{CID_B}"))
    public.result = True
    clock = FakeClock(NOW).install(monkeypatch)
    return RetryHarness(env, clock, monkeypatch, marketplace_page, tmp_path)


def seed_published(env, posted_at: datetime, *, campaign_id: str = CID_A, url: str = POST_URL_1, key: str = "k-li4") -> int:
    return env.seed.post(
        "ig1",
        posted_at,
        key=key,
        campaign_id=campaign_id,
        post_url=url,
        post_id=url.rstrip("/").rsplit("/", 1)[-1],
        verified_public=1,
        short_confirmed=1,
    )


# ============================================================================
# LI4: Exact 3-minute recheck spacing (2m59s, 3m00s, 3m01s)
# ============================================================================
def test_LI4_three_minute_recheck_boundaries_2m59s_3m00s(rh: RetryHarness):
    pid = seed_published(rh.env, NOW, key="li4-3m-exact")
    before_fail = rh.failure_snapshot()
    rh.show_closed(CLOSED_REASON)

    # First check at p + 5m00s sees closure -> earliest next check is p + 8m00s
    rh.clock.set(NOW + timedelta(minutes=5, seconds=0))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1
    assert rh.sub_rows(pid) == [], "closure inside 30m window writes no final submission row"
    assert swin.intake_hold(rh.env.conn, pid) is not None
    assert rh.failure_snapshot() == before_fail

    # At p + 7m59s (2m59s after closure): must NOT recheck yet
    rh.clock.set(NOW + timedelta(minutes=7, seconds=59))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1, "must not check before t + 3 minutes (2m59s)"

    # At p + 8m00s (exact 3m00s after closure): MUST check again, and reopen succeeds
    rh.show_open()
    rh.clock.set(NOW + timedelta(minutes=8, seconds=0))
    rh.run_submit_stage()
    assert len(rh.check_times) == 2, "must allow recheck at exact t + 3m00s"
    assert rh.sub_rows(pid)[0][0] == "submitted"
    assert rh.submitted_urls == [POST_URL_1]
    assert swin.intake_hold(rh.env.conn, pid) is None
    assert rh.failure_snapshot() == before_fail


def test_LI4_three_minute_recheck_just_after_3m01s(rh: RetryHarness):
    pid = seed_published(rh.env, NOW, key="li4-3m01s")
    rh.show_closed(CLOSED_REASON)

    rh.clock.set(NOW + timedelta(minutes=5, seconds=0))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1

    rh.show_open()
    rh.clock.set(NOW + timedelta(minutes=8, seconds=1))
    rh.run_submit_stage()
    assert len(rh.check_times) == 2
    assert rh.sub_rows(pid)[0][0] == "submitted"


# ============================================================================
# LI4: Exact 29-minute cap (t = 27m, t = 28m59s, t = 29m00s, t = 29m30s)
# ============================================================================
@pytest.mark.parametrize("closure_min, closure_sec", [(27, 0), (28, 59)])
def test_LI4_next_check_capped_at_p_plus_29_minutes_when_t_lt_29m(
    rh: RetryHarness, closure_min: int, closure_sec: int
):
    pid = seed_published(rh.env, NOW, key=f"li4-cap-{closure_min}-{closure_sec}")
    rh.show_closed(CLOSED_REASON)

    rh.clock.set(NOW + timedelta(minutes=closure_min, seconds=closure_sec))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1
    assert rh.sub_rows(pid) == []

    # Just before p + 29m00s: not due yet (when closure was before 28m59s)
    if (closure_min, closure_sec) == (27, 0):
        rh.clock.set(NOW + timedelta(minutes=28, seconds=59))
        rh.run_submit_stage()
        assert len(rh.check_times) == 1, "must wait until p + 29m00s cap"

    # At exact p + 29m00s: MUST check again!
    rh.show_open()
    rh.clock.set(NOW + timedelta(minutes=29, seconds=0))
    rh.run_submit_stage()
    assert len(rh.check_times) == 2, f"closure at {closure_min}m{closure_sec:02d}s must recheck at p + 29m00s"
    assert rh.sub_rows(pid)[0][0] == "submitted"


@pytest.mark.parametrize("closure_min, closure_sec", [(29, 0), (29, 30)])
def test_LI4_closure_at_or_after_p_plus_29m_is_not_capped_back_and_expires_after_30m(
    rh: RetryHarness, closure_min: int, closure_sec: int
):
    pid = seed_published(rh.env, NOW, key=f"li4-nocap-{closure_min}-{closure_sec}")
    rh.show_closed(CLOSED_REASON)

    rh.clock.set(NOW + timedelta(minutes=closure_min, seconds=closure_sec))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1
    assert rh.sub_rows(pid) == []

    # Even if page reopens at p + 29m59s, next check is t + 3m (> 30m), so no check at 29m59s or 30m00s
    rh.show_open()
    rh.clock.set(NOW + timedelta(minutes=29, seconds=59))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1, "t >= 29m sets next check to t + 3m, not earlier"

    rh.clock.set(NOW + timedelta(minutes=30, seconds=0))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1

    # At p + 30m01s: expires with one expired row and one owner notice
    rh.clock.set(NOW + timedelta(minutes=30, seconds=1))
    rh.run_submit_stage()
    rows = rh.sub_rows(pid)
    assert len(rows) == 1 and rows[0][0] == "expired", rows


# ============================================================================
# LI5: Exact 30-minute deadline (29m59s, 30m00s, 30m01s), expiry row, one notice,
#      post preserved, and later passes leave row alone
# ============================================================================
@pytest.mark.parametrize("recheck_sec, expect_submit", [(29 * 60 + 59, True), (30 * 60, True), (30 * 60 + 1, False)])
def test_LI5_deadline_boundaries_after_intake_wait_29m59s_30m00s_30m01s(
    rh: RetryHarness, recheck_sec: int, expect_submit: bool
):
    pid = seed_published(rh.env, NOW, key=f"li5-win-{recheck_sec}")
    rh.show_closed("Currently not accepting clips")

    # Initial closure at p + 25m -> next check capped at p + 28m (eligible at 29m59s and 30m00s)
    rh.clock.set(NOW + timedelta(minutes=25))
    rh.run_submit_stage()
    assert len(rh.check_times) == 1
    assert rh.sub_rows(pid) == []

    rh.show_open()
    rh.clock.set(NOW + timedelta(seconds=recheck_sec))
    rh.run_submit_stage()

    rows = rh.sub_rows(pid)
    if expect_submit:
        assert len(rows) == 1 and rows[0][0] == "submitted", f"sec={recheck_sec} expected submitted: {rows}"
        assert rh.submitted_urls == [POST_URL_1]
        assert swin.intake_hold(rh.env.conn, pid) is None
    else:
        assert len(rows) == 1 and rows[0][0] == "expired", f"sec={recheck_sec} expected expired: {rows}"
        assert rh.submitted_urls == []
        ref = str(rows[0][1] or "").lower()
        assert "not accepting" in ref, f"expired row must include visible reason: {rows[0]}"
        assert "30" in ref or "never submitted" in ref or "not submitted" in ref, (
            f"expired row must record that public post was never submitted within 30 minutes: {rows[0]}"
        )


def test_LI5_expiry_writes_one_row_one_post_specific_notice_preserves_post_and_later_passes_are_noop(
    rh: RetryHarness,
):
    pid1 = seed_published(rh.env, NOW, campaign_id=CID_A, url=POST_URL_1, key="li5-exp-1")
    pid2 = seed_published(rh.env, NOW, campaign_id=CID_A, url=POST_URL_2, key="li5-exp-2")
    before_fail = rh.failure_snapshot()
    rh.show_closed("Status: Submissions closed")

    # Closure seen for both posts inside the window
    rh.clock.set(NOW + timedelta(minutes=2))
    loop.submit_stage(rh.env.conn, rh.env.cfg, now=rh.clock.now(), post_id=pid1)
    rh.clock.set(NOW + timedelta(minutes=8))
    loop.submit_stage(rh.env.conn, rh.env.cfg, now=rh.clock.now(), post_id=pid2)
    assert rh.sub_rows(pid1) == [] and rh.sub_rows(pid2) == []

    # Past 30 minutes: both expire, each gets ONE expired row and ONE post-specific owner notice
    rh.clock.set(NOW + timedelta(minutes=30, seconds=1))
    rh.run_submit_stage()

    rows1 = rh.sub_rows(pid1)
    rows2 = rh.sub_rows(pid2)
    assert len(rows1) == 1 and rows1[0][0] == "expired"
    assert len(rows2) == 1 and rows2[0][0] == "expired"
    assert "submissions closed" in str(rows1[0][1]).lower()
    assert "submissions closed" in str(rows2[0][1]).lower()

    expiry_notices = [n for n in rh.notices() if POST_URL_1 in n or POST_URL_2 in n or str(pid1) in n or str(pid2) in n]
    assert len(expiry_notices) >= 2, f"expected post-specific notices for both expired posts: {rh.notices()}"
    notices_after_first_expiry = list(rh.notices())

    # Public posts are NEVER deleted or altered
    assert rh.post_row(pid1)[0] == "published" and rh.post_row(pid1)[1] == POST_URL_1
    assert rh.post_row(pid2)[0] == "published" and rh.post_row(pid2)[1] == POST_URL_2

    # Marketplace reopens later; subsequent passes leave rows alone, never submit again, emit no extra notice
    rh.show_open()
    for extra_min in (31, 35, 45, 60):
        rh.clock.set(NOW + timedelta(minutes=extra_min))
        rh.run_submit_stage()

    assert rh.sub_rows(pid1) == rows1
    assert rh.sub_rows(pid2) == rows2
    assert rh.submitted_urls == [], "expired links must never be submitted again"
    assert rh.notices() == notices_after_first_expiry, "later passes must not repeat expiry notices"
    assert rh.failure_snapshot() == before_fail


# ============================================================================
# LI4 + LI5: Every order of closing and opening again inside the 30 minutes
# ============================================================================
@pytest.mark.parametrize(
    "name, open_intervals, expect_status",
    [
        # Closed right after publish, opens once early
        ("closed_then_open_early", [(4, 35)], "submitted"),
        # Stays closed across several 3m checks, opens right before 29m cap
        ("closed_many_then_open_at_29m", [(28.5, 35)], "submitted"),
        # Closes, briefly opens between checks (missed), closes again, opens later
        ("closed_open_closed_open", [(2, 3), (11, 35)], "submitted"),
        # Closes, briefly opens between checks, closes again, stays closed past 30m
        ("closed_open_closed_expires", [(2, 3), (8, 9)], "expired"),
        # Stays closed all 30 minutes, opens only after 30m
        ("closed_until_31m_expires", [(31, 40)], "expired"),
        # Opens at 29m30s after closure at 26m -> checked at 29m (closed), next check 32m -> expires
        ("closed_at_29m_then_opens_29m30s_expires", [(29.5, 35)], "expired"),
        # Multiple flickers, open at a 3m check point (minute 13)
        ("flicker_open_at_minute_13", [(2, 2.5), (5, 5.5), (12.5, 13.5), (20, 21)], "submitted"),
    ],
)
def test_LI4_LI5_every_order_of_closing_and_opening_inside_30_minutes(
    rh: RetryHarness,
    name: str,
    open_intervals: list[tuple[float, float]],
    expect_status: str,
):
    pid = seed_published(rh.env, NOW, key=f"li4-seq-{name}")
    before_fail = rh.failure_snapshot()

    def is_open_at(minute: float) -> bool:
        return any(lo <= minute <= hi for lo, hi in open_intervals)

    # Drive submit_stage every minute from minute 1 through minute 35
    for minute in range(1, 36):
        rh.clock.set(NOW + timedelta(minutes=minute))
        if is_open_at(float(minute)):
            rh.show_open()
        else:
            rh.show_closed(CLOSED_REASON)
        rh.run_submit_stage()

    # Verify recheck spacing invariants on all recorded marketplace checks
    checks = [ts for ts, check_pid, _cid in rh.check_times if check_pid == pid]
    assert checks, f"{name}: expected at least one submit check"
    for ts in checks:
        assert ts <= NOW + timedelta(minutes=30), f"{name}: check at {ts} exceeded p + 30m"
    for prev, nxt in zip(checks, checks[1:]):
        cap = NOW + timedelta(minutes=29)
        expected = min(prev + timedelta(minutes=3), cap) if prev < cap else prev + timedelta(minutes=3)
        assert nxt >= expected, f"{name}: recheck at {nxt} happened before {expected} (prev={prev})"

    rows = rh.sub_rows(pid)
    assert len(rows) == 1 and rows[0][0] == expect_status, f"{name}: got rows={rows}"
    if expect_status == "submitted":
        assert rh.submitted_urls == [POST_URL_1]
        assert swin.intake_hold(rh.env.conn, pid) is None
    else:
        assert rh.submitted_urls == []
        assert any(POST_URL_1 in n or str(pid) in n for n in rh.notices()), rh.notices()

    assert rh.post_row(pid)[0] == "published"
    assert rh.failure_snapshot() == before_fail


# ============================================================================
# LI4: End-to-end closed between publishing and submitting + posting pass gate
# ============================================================================
def test_LI4_closed_between_publishing_and_submitting_blocks_new_uploads_until_resolved(
    make_env, public, monkeypatch, marketplace_page, tmp_path
):
    created = iso(NOW - timedelta(days=15))
    env = make_env([
        {"id": "ig1", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": IG_HANDLE},
        {"id": "ig2", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": "ig_live_2"},
    ])
    public.result = True
    clock = FakeClock(NOW).install(monkeypatch)
    server = CampaignPageServer(clock).start()
    client = RecordingPoliteClient(server.port)
    try:
        world = LiveIntakeWorld(env, tmp_path, server, clock, client, monkeypatch)
        world.campaign(CID_A, "Alpha", 95.0)
        world.campaign(CID_B, "Beta", 60.0)
        world.clip(CID_A, "a1", score=95.0)
        clip_b = world.clip(CID_B, "b1", score=70.0)
        server.set_open(CID_A)
        server.set_open(CID_B)

        # Step 1: Prepare marketplace closed right after publish so inline submit sees closure or skip inline submit
        rh = RetryHarness(env, clock, monkeypatch, marketplace_page, tmp_path)
        rh.show_closed("Status: Not accepting submissions")
        out_post = world.post_stage("ig1")
        assert out_post["action"] == "post", out_post
        assert world.posted_campaigns() == [CID_A]
        post_id_a = world.all_post_rows()[0][0]
        post_url_a = world.all_post_rows()[0][5]

        # Step 2: Campaign A closes between publishing and submitting!
        clock.set(NOW + timedelta(minutes=2))
        rh.run_submit_stage()
        assert rh.sub_rows(post_id_a) == []
        assert swin.intake_hold(env.conn, post_id_a) is not None

        # Step 3 (LI4): At p + 20m (past the 15m machine-wide post gap, still inside 30m deadline),
        # while post A has an active intake wait, posting pass must NOT begin another upload!
        clock.set(NOW + timedelta(minutes=20))
        clicks_before = len(world.publish_clicks)
        out_blocked = world.post_stage("ig2")
        assert out_blocked["action"] == "skip", (
            f"posting pass must not start another upload during active intake wait: {out_blocked}"
        )
        assert "machine-wide" not in str(out_blocked.get("reason", "")).lower(), (
            f"expected intake wait hold, not machine-wide gap: {out_blocked}"
        )
        assert len(world.publish_clicks) == clicks_before
        assert world.clip_status(clip_b) == "ready"

        # Step 4: Campaign A reopens at p + 21m (past 3m recheck) -> submits same link!
        rh.show_open()
        clock.set(NOW + timedelta(minutes=21))
        rh.run_submit_stage()
        assert rh.sub_rows(post_id_a)[0][0] == "submitted"
        assert rh.submitted_urls == [post_url_a]
        assert swin.intake_hold(env.conn, post_id_a) is None

        # Step 5: Once intake wait is cleared, posting pass resumes and posts campaign B!
        clock.set(NOW + timedelta(minutes=22))
        out_resumed = world.post_stage("ig2")
        assert out_resumed["action"] == "post", out_resumed
        assert world.posted_campaigns() == [CID_A, CID_B]
    finally:
        client.close()
        server.stop()


def test_LI4_posting_pass_resumes_after_intake_wait_expires_past_30m(
    make_env, public, monkeypatch, marketplace_page, tmp_path
):
    created = iso(NOW - timedelta(days=15))
    env = make_env([
        {"id": "ig1", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": IG_HANDLE},
        {"id": "ig2", "platform": "instagram", "niche": PODCASTS, "created_at": created, "handle": "ig_live_2"},
    ])
    public.result = True
    clock = FakeClock(NOW).install(monkeypatch)
    server = CampaignPageServer(clock).start()
    client = RecordingPoliteClient(server.port)
    try:
        world = LiveIntakeWorld(env, tmp_path, server, clock, client, monkeypatch)
        world.campaign(CID_A, "Alpha", 95.0)
        world.campaign(CID_B, "Beta", 60.0)
        world.clip(CID_A, "a1", score=95.0)
        world.clip(CID_B, "b1", score=70.0)
        server.set_open(CID_A)
        server.set_open(CID_B)

        rh = RetryHarness(env, clock, monkeypatch, marketplace_page, tmp_path)
        rh.show_closed("Status: Paused")
        world.post_stage("ig1")
        post_id_a = world.all_post_rows()[0][0]
        clock.set(NOW + timedelta(minutes=2))
        rh.run_submit_stage()
        assert swin.intake_hold(env.conn, post_id_a) is not None

        # Blocked at p + 30m00s (still inside deadline!)
        clock.set(NOW + timedelta(minutes=30, seconds=0))
        out_at_30 = world.post_stage("ig2")
        assert out_at_30["action"] == "skip", f"at p + 30m00s intake wait is still inside deadline: {out_at_30}"

        # Past p + 30m01s: submit_stage expires it and posting pass resumes!
        clock.set(NOW + timedelta(minutes=30, seconds=1))
        rh.run_submit_stage()
        assert rh.sub_rows(post_id_a)[0][0] == "expired"
        rh.show_open()
        out_after = world.post_stage("ig2")
        assert out_after.get("status") == "published", (out_after, world.all_post_rows(), world.log_text()[-600:])
        assert world.posted_campaigns() == [CID_A, CID_B]
    finally:
        client.close()
        server.stop()
