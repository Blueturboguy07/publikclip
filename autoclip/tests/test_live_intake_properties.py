"""Property-based tests for live campaign intake rules (LI1 to LI5).

Tests generated sequences of upload durations, clock skews, outage schedules,
and arbitrary close/open orders inside the 30-minute submission window.
Non-vacuity counters ensure every guarded branch is actually exercised.
"""
from __future__ import annotations

import tempfile
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import conftest
from autoclip import campaignstatus as cs
from autoclip import config, db, loop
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

PROP_SETTINGS = dict(
    max_examples=25,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Allow loopback 127.0.0.1 HTTP server only; block external network and subprocesses."""
    return install_loopback_only_guards(monkeypatch)


@contextmanager
def live_world():
    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        created = iso(NOW - timedelta(days=15))
        (home / "accounts.yaml").write_text(
            conftest.json.dumps({
                "settings": {
                    "timezone": "UTC",
                    "data_dir": str(root / "data"),
                    "publikclip_repo": str(root / "repo"),
                    "publikclip_home": str(root / "pkhome"),
                },
                "accounts": [
                    {
                        "id": "ig1",
                        "platform": "instagram",
                        "niche": PODCASTS,
                        "created_at": created,
                        "handle": IG_HANDLE,
                        "profile_dir": str(home / "profiles" / "ig1"),
                        "active_hours": [0, 23],
                    }
                ],
            }),
            encoding="utf-8",
        )
        cfg = config.load(home)
        conn = db.connect(cfg)
        env = conftest.Env(home=home, cfg=cfg, conn=conn, seed=conftest.Seeder(conn))
        clock = FakeClock(NOW).install(mp)
        server = CampaignPageServer(clock).start()
        client = RecordingPoliteClient(server.port)
        try:
            yield LiveIntakeWorld(env, root, server, clock, client, mp)
        finally:
            client.close()
            server.stop()
            conn.close()


# ============================================================================
# LI1 Property: At every publish click, newest accepting read is in [0, 15s]
# ============================================================================
def test_LI1_property_every_publish_click_has_fresh_non_future_accepting_reading():
    stats = {"posted_a": 0, "aborted_to_b": 0, "reread": 0}

    @settings(**PROP_SETTINGS)
    @given(
        upload_s=st.sampled_from([-2, 0, 5, 14, 15, 16, 20, 45]),
        close_mid_upload=st.booleans(),
        prior_age_s=st.sampled_from([None, 5, 600, 3600]),
    )
    def _check(upload_s: int, close_mid_upload: bool, prior_age_s: int | None) -> None:
        with live_world() as w:
            w.campaign(CID_A, "Alpha", 95.0)
            w.campaign(CID_B, "Beta", 60.0)
            clip_a = w.clip(CID_A, "a1", score=95.0)
            w.clip(CID_B, "b1", score=70.0)
            if prior_age_s is not None:
                w.store_reading(CID_A, True, prior_age_s)
            w.server.set_open(CID_A)
            w.server.set_open(CID_B)

            def hook():
                if upload_s < 0:
                    w.clock.set(w.clock.now() + timedelta(seconds=upload_s))
                elif upload_s > 0:
                    w.clock.advance(timedelta(seconds=upload_s))
                if close_mid_upload:
                    w.server.set_closed(CID_A, data_status="paused", status_line="Not accepting submissions")
                    w.upload_duration_s = 0.0

            w.before_publish_hook = hook
            out = w.post_stage("ig1")

            assert out["action"] == "post", out
            assert len(w.publish_clicks) == 1
            click = w.publish_clicks[0]
            must_reread = upload_s > 15 or upload_s < 0

            if must_reread and close_mid_upload:
                assert w.posted_campaigns() == [CID_B]
                assert w.clip_status(clip_a) == "ready"
                assert cs.latest(w.env.conn, CID_A).accepting is False
                stats["aborted_to_b"] += 1
            else:
                # Either A stayed open, or A's selection reading was still <= 15s old and >= 0s
                posted_cid = w.posted_campaigns()[0]
                hits = w.server.hits_for(posted_cid)
                assert hits, "posted campaign must have been read live in this pass"
                age_s = (click.ts - hits[-1].clock_ts).total_seconds()
                assert 0.0 <= age_s <= 15.0, f"reading age at publish click out of [0, 15]: {age_s}s"
                if posted_cid == CID_A:
                    stats["posted_a"] += 1
                    if must_reread:
                        assert len(hits) >= 2
                        stats["reread"] += 1
                else:
                    stats["aborted_to_b"] += 1

    _check()
    assert stats["posted_a"] > 0 and stats["aborted_to_b"] > 0 and stats["reread"] > 0, stats


# ============================================================================
# LI4 + LI5 Property: Arbitrary close/open schedules inside 30-minute window
# ============================================================================
def test_LI4_LI5_property_arbitrary_close_open_schedules_preserve_all_invariants(monkeypatch, marketplace_page):
    stats = {"submitted": 0, "expired": 0, "reopened": 0}
    marketplace_page("Submitted")

    @settings(**PROP_SETTINGS)
    @given(
        first_check_min=st.integers(min_value=1, max_value=10),
        open_mask=st.lists(st.booleans(), min_size=35, max_size=35),
    )
    def _check(first_check_min: int, open_mask: list[bool]) -> None:
        # Force closed at first_check_min so every example enters the LI4 intake wait
        schedule = list(open_mask)
        schedule[first_check_min - 1] = False

        with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            created = iso(NOW - timedelta(days=15))
            (home / "accounts.yaml").write_text(
                conftest.json.dumps({
                    "settings": {
                        "timezone": "UTC",
                        "data_dir": str(root / "data"),
                        "publikclip_repo": str(root / "repo"),
                        "publikclip_home": str(root / "pkhome"),
                    },
                    "accounts": [
                        {
                            "id": "ig1",
                            "platform": "instagram",
                            "niche": PODCASTS,
                            "created_at": created,
                            "profile_dir": str(home / "profiles" / "ig1"),
                            "active_hours": [0, 23],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            cfg = config.load(home)
            conn = db.connect(cfg)
            env = conftest.Env(home=home, cfg=cfg, conn=conn, seed=conftest.Seeder(conn))
            env.seed.campaign(make_campaign(id=CID_A, url=f"https://www.contentrewards.example/c/{CID_A}"))
            clock = FakeClock(NOW).install(mp)
            import autoclip.post as postmod
            import autoclip.submit as submod

            mp.setattr(postmod, "public_check", lambda *_a, **_k: True)
            mp.setattr(submod, "public_check", lambda *_a, **_k: True, raising=False)
            mp.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, "ok"))

            post_url = "https://www.instagram.com/reel/PROP001/"
            pid = env.seed.post(
                "ig1",
                NOW,
                key="prop-li4",
                campaign_id=CID_A,
                post_url=post_url,
                post_id="PROP001",
                verified_public=1,
                short_confirmed=1,
            )

            checks: list = []
            real_submit_post = cr_sub.submit_post

            def spy(c, g, *, post, campaign):
                checks.append(clock.now())
                return real_submit_post(c, g, post=post, campaign=campaign)

            mp.setattr(cr_sub, "submit_post", spy)

            try:
                for minute in range(first_check_min, 36):
                    clock.set(NOW + timedelta(minutes=minute))
                    is_open = schedule[minute - 1]
                    conftest._PAGE.update(
                        active=True,
                        text="Submitted" if is_open else "Status: Not accepting submissions",
                        clicked=False,
                        typed="",
                        pressed=False,
                        ticked=False,
                        accepting=is_open,
                        button=is_open,
                    )
                    loop.submit_stage(conn, cfg, now=clock.now())

                # Every marketplace check must be inside p + 30 minutes
                for ts in checks:
                    assert ts <= NOW + timedelta(minutes=30), f"check past 30m deadline: {ts}"

                # Every recheck must obey the 3-minute spacing / 29-minute cap
                cap = NOW + timedelta(minutes=29)
                for prev, nxt in zip(checks, checks[1:]):
                    expected = min(prev + timedelta(minutes=3), cap) if prev < cap else prev + timedelta(minutes=3)
                    assert nxt >= expected, f"recheck {nxt} < expected {expected} (prev={prev})"

                rows = env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (pid,))
                assert len(rows) == 1, f"expected exactly 1 final submission row: {rows}"
                status = rows[0][0]
                assert status in ("submitted", "expired"), rows

                # Public post is never deleted
                prow = env.rows("SELECT status, post_url FROM posts WHERE id=?", (pid,))[0]
                assert prow == ("published", post_url)

                # Failure counters untouched
                fail_kv = env.rows(
                    "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' OR key LIKE 'cooldown:%'"
                )
                assert fail_kv == []
                assert env.rows("SELECT sig FROM fix_signatures") == []

                notices = [ln for ln in needs_you_text(cfg).splitlines() if ln.lstrip().startswith("- ") and (post_url in ln or f"Post {pid} " in ln or f"post {pid} " in ln.lower())]
                if status == "submitted":
                    assert swin.intake_hold(conn, pid) is None
                    assert notices == []
                    stats["submitted"] += 1
                    if len(checks) >= 2:
                        stats["reopened"] += 1
                else:
                    assert len(notices) == 1, f"expected exactly 1 post-specific expiry notice: {notices}"
                    stats["expired"] += 1
            finally:
                conn.close()

    _check()
    assert stats["submitted"] > 0 and stats["expired"] > 0 and stats["reopened"] > 0, stats
