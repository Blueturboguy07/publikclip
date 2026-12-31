"""SF3 and SF5: expiry and owner notices through the Clipster submit and loop entry points."""
from datetime import timedelta
import json
from tempfile import mkdtemp
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import db, digest, loop
from test_clipster_links import clipster_clip, clipster_post, read_list, start
from test_contentrewards_required_sound import log_records
from unpaidkit import account

PROPERTY = dict(max_examples=14, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
EXPIRY = "older than 24 h, never submitted"
NOTICE_HANDLE = "ig1.clips"


def check_expiry(make_env, monkeypatch, tmp_path, offset, tried=True, error=None, repeats=2):
    with monkeypatch.context() as patch:
        w, api = start(make_env, patch, tmp_path, name=Path(mkdtemp(prefix="sf3-", dir=tmp_path)).name)
        try:
            pid = clipster_post(w, "OLDPOST", "ig1")
            posted = w.now
            age = timedelta(hours=24, seconds=offset)
            w.clock.set(posted + age)
            if tried:
                db.kv_set(w.conn, f"last:submit_try:{pid}", (posted + timedelta(hours=1)).isoformat())
            if error is not None:
                db.kv_set(w.conn, f"err:submit:{pid}", error)
            if age <= timedelta(hours=24):  # SF3: stay eligible at the exact boundary.
                api.accounts[NOTICE_HANDLE] = {"platform": "instagram", "connected": True}
            for attempt in range(repeats):
                loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)
                if not tried and offset > 0 and attempt == 0:
                    initial_rows = w.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (pid,))
                    assert not any(status == "expired" for status, _ in initial_rows), (
                        f"SF3: no previous submit try, got {initial_rows}, requests={len(api.asked)}"
                    )
                w.restart()
            rows = w.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (pid,))
            warnings = [entry for entry in log_records(w.env)
                        if entry.get("notify_owner") and str(entry.get("level", "")).lower() in {"warn", "warning"}
                        and "expir" in json.dumps(entry).lower()]
            if tried and offset > 0:
                reason = EXPIRY if error is None else f"{EXPIRY}; last error: {error}"
                assert len(rows) == 1 and rows[0][0] == "expired" and rows[0][1].startswith(reason), f"SF3: one expiry row for offset {offset}, got {rows}"
                assert len(warnings) == 1, "SF3: one owner warning across restart"
                assert not api.asked and not api.taken, "SF3: expired post cannot reach Clipster"
            elif offset <= 0:
                assert [status for status, _ in rows] == ["submitted"], f"SF3: can earn at age {age}"
                assert len(api.taken) == 1
            if offset <= 0:
                assert warnings == []
        finally:
            w.conn.close()


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("error", [None, "linked account needs reconnecting"])
def test_sf3_expiry_border(make_env, monkeypatch, tmp_path, offset, error):
    check_expiry(make_env, monkeypatch, tmp_path, offset, error=error)


def test_sf3_never_tried_post_has_no_expiry_row(make_env, monkeypatch, tmp_path):
    check_expiry(make_env, monkeypatch, tmp_path, 1, tried=False)


@seed(4103)
@settings(**PROPERTY)
@given(st.integers(1, 36000), st.integers(2, 5))
def test_sf3_expiry_and_restart_property(make_env, monkeypatch, tmp_path, offset, repeats):
    check_expiry(make_env, monkeypatch, tmp_path, offset, error="account unavailable", repeats=repeats)


def handle_notices(w, handle):
    path = w.cfg.logs_dir / "needs-you.md"
    return [line for line in path.read_text(encoding="utf-8").splitlines() if
            "clipster" in line.lower() and handle in line.lower()] if path.exists() else []


def assert_digest(w, expected, known):
    lines = digest.needs_owner(w.conn, w.cfg, w.now)
    assert {handle: sum(handle in line.lower() for line in lines) for handle in known} == {
        handle: int(handle in expected) for handle in known
    }, f"SF5: digest should name {expected} once each"


@pytest.mark.parametrize("first_stage", ["heavy", "post"])
def test_sf5_link_notice_restart_fix_and_break(make_env, monkeypatch, tmp_path, first_stage):
    w, api = start(make_env, monkeypatch, tmp_path, accounts=[account("ig1", "instagram"), account("yt1", "youtube")])
    key = f"clipster:unlinked_notified:{NOTICE_HANDLE}"
    try:
        clipster_clip(w, "notice")
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        assert handle_notices(w, NOTICE_HANDLE) == [], "SF5: wait for the first linked list"
        read_list(w, api, ["someone.else"])
        if first_stage == "heavy":
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
        else:
            loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert len(handle_notices(w, NOTICE_HANDLE)) == 1, "SF5: first eligible tick tells the owner"
        assert db.kv_get(w.conn, key) is not None
        assert_digest(w, {NOTICE_HANDLE}, [NOTICE_HANDLE, "yt1.clips"])
        result = loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1", dry_run=True)
        assert NOTICE_HANDLE in result[0]["reason"].lower(), "SF5: show the handle in the no-clip reason"

        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        assert len(handle_notices(w, NOTICE_HANDLE)) == 1, "SF5: restart cannot repeat the warning"
        read_list(w, api, [" @IG1.Clips "])
        assert db.kv_get(w.conn, key) is None, "SF5: linked handle clears the warning key"
        assert_digest(w, set(), [NOTICE_HANDLE, "yt1.clips"])
        read_list(w, api, ["someone.else"])
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        assert len(handle_notices(w, NOTICE_HANDLE)) == 2, "SF5: report a new break after recovery"
    finally:
        w.conn.close()


@seed(4105)
@settings(**PROPERTY)
@given(st.sets(st.sampled_from([1, 2, 3])), st.integers(0, 2))
def test_sf5_notice_set_property(make_env, monkeypatch, tmp_path, linked, campaign_count):
    with monkeypatch.context() as patch:
        accounts = [account(f"ig{i}", "instagram") for i in (1, 2, 3)] + [account("yt1", "youtube")]
        names = {i: f"ig{i}.clips" for i in (1, 2, 3)}
        w, api = start(make_env, patch, tmp_path, accounts=accounts,
                       name=Path(mkdtemp(prefix="sf5-", dir=tmp_path)).name)
        try:
            read_list(w, api, ["someone.else", *(names[i] for i in sorted(linked))])
            if campaign_count == 0:
                w.conn.execute("UPDATE campaigns SET status='done' WHERE source='clipster'")
                w.conn.commit()
            for n in range(campaign_count):
                clipster_clip(w, f"notice-{n}")
            if campaign_count == 2:
                # Include a second matching campaign, even if it has no ready clip yet.
                from test_clipster_in_loop import seed_camp

                seed_camp(w.conn, "clipster-podcast-b", status="joined", platforms=["instagram"])
            for _ in range(2):
                loop.pick_heavy_job(w.conn, w.cfg, w.now)
            expected = {names[i] for i in names.keys() - linked} if campaign_count else set()  # SF5
            assert_digest(w, expected, [*names.values(), "yt1.clips"])
            assert {name: len(handle_notices(w, name)) for name in [*names.values(), "yt1.clips"]} == {
                name: int(name in expected) for name in [*names.values(), "yt1.clips"]
            }, "SF5: one notice per fitting unlinked handle"
        finally:
            w.conn.close()


@pytest.mark.parametrize("obstacle", ["paused", "expired", "stopped", "compliance", "lane"])
def test_sf5_only_currently_fitting_campaigns_raise_notice(make_env, monkeypatch, tmp_path, obstacle):
    from test_clipster_in_loop import seed_camp

    w, api = start(make_env, monkeypatch, tmp_path, accounts=[account("ig1", "instagram")])
    try:
        read_list(w, api, ["someone.else"])
        w.conn.execute("UPDATE campaigns SET status='done' WHERE source='clipster'")
        w.conn.commit()
        fields = {}
        if obstacle == "expired":
            fields["ends_at"] = (w.now - timedelta(seconds=1)).isoformat()
        elif obstacle == "stopped":
            w.env.seed.event("marketplace:clipster", w.now, "login_required", "profile stopped")
            assert db.blocked_until(w.conn, "marketplace:clipster", now=w.now) > w.now
        elif obstacle == "compliance":
            fields["cpm_by_platform"] = {"instagram": 0.0}
        elif obstacle == "lane":
            fields.update(title="Esports Gaming Highlights", brief="Clip FPS tournaments and esports gaming highlights.")
        seed_camp(w.conn, "clipster-screened", status="joined", platforms=["instagram"], **fields)
        if obstacle == "paused":
            db.set_paused_flag(w.conn, "clipster-screened", "Paused by marketplace", w.now)
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        assert handle_notices(w, NOTICE_HANDLE) == [], f"SF5: {obstacle} campaign does not fit"
        assert_digest(w, set(), [NOTICE_HANDLE])
    finally:
        w.conn.close()


def test_sf3_failed_attempt_then_reconnect_still_earns(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path, linked={NOTICE_HANDLE: ("instagram", False)})
    try:
        pid = clipster_post(w, "RECOVER", "ig1")
        posted = w.now
        loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)
        assert not api.taken
        assert db.kv_get(w.conn, f"last:submit_try:{pid}") is not None
        w.restart()
        w.clock.set(posted + timedelta(hours=24, seconds=-1))
        api.accounts[NOTICE_HANDLE]["connected"] = True
        loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)
        w.clock.set(posted + timedelta(hours=24, seconds=1))
        loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)
        assert w.rows("SELECT status FROM submissions WHERE post_id=?", (pid,)) == [("submitted",)], (
            "SF3: recovery before the deadline leaves one successful row"
        )
        assert len(api.taken) == 1, "SF3: a later pass cannot submit or expire the post again"
    finally:
        w.conn.close()


@pytest.mark.parametrize("how_ended", ["expires", "resumed"])
@pytest.mark.parametrize("after_stage", ["heavy", "post"])
def test_sf5_marketplace_stop_starts_holds_and_ends(make_env, monkeypatch, tmp_path, how_ended, after_stage):
    w, api = start(make_env, monkeypatch, tmp_path, accounts=[account("ig1", "instagram"), account("yt1", "youtube")])
    key = f"clipster:unlinked_notified:{NOTICE_HANDLE}"
    try:
        read_list(w, api, ["someone.else"])
        clipster_clip(w, "stop-lifecycle")
        # Before the stop starts, the digest already knows the handle needs linking.
        assert_digest(w, {NOTICE_HANDLE}, [NOTICE_HANDLE, "yt1.clips"])

        # Stop starts: nothing is noticed through either loop stage or the digest.
        started = w.now
        w.env.seed.event("marketplace:clipster", started, "login_required", "profile stopped")
        until = db.blocked_until(w.conn, "marketplace:clipster", now=started)
        assert until is not None and until > started, "SF5 precondition: marketplace stop is active"
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert handle_notices(w, NOTICE_HANDLE) == [], "SF5: no notice when marketplace stop starts"
        assert db.kv_get(w.conn, key) is None, "SF5: no notified key recorded while stopped"
        assert_digest(w, set(), [NOTICE_HANDLE, "yt1.clips"])

        # Stop holds across restart and right up to one second before it ends.
        midpoint = started + (until - started) / 2
        w.clock.set(midpoint)
        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert handle_notices(w, NOTICE_HANDLE) == [], "SF5: still quiet while marketplace stop holds"
        assert db.kv_get(w.conn, key) is None
        assert_digest(w, set(), [NOTICE_HANDLE, "yt1.clips"])

        w.clock.set(until - timedelta(seconds=1))
        assert db.blocked_until(w.conn, "marketplace:clipster", now=w.now) == until
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert handle_notices(w, NOTICE_HANDLE) == [], "SF5: still quiet one second before stop ends"
        assert db.kv_get(w.conn, key) is None
        assert_digest(w, set(), [NOTICE_HANDLE, "yt1.clips"])
        # Evaluating the digest at the exact stop-end timestamp must use the supplied `now`, not the wall clock.
        at_end = digest.needs_owner(w.conn, w.cfg, until)
        assert sum(NOTICE_HANDLE in line.lower() for line in at_end) == 1, (
            "SF5: digest evaluated at stop end lists the unlinked handle using the supplied now"
        )

        # Stop ends, either by reaching its end time or by an explicit resume event.
        if how_ended == "expires":
            w.clock.set(until)
            before_end = digest.needs_owner(w.conn, w.cfg, until - timedelta(seconds=1))
            assert all(NOTICE_HANDLE not in line.lower() for line in before_end), (
                "SF5: digest evaluated before stop end stays quiet even when wall clock is past end"
            )
        else:
            w.env.seed.event("marketplace:clipster", w.now, "resumed", "owner signed back in")
        assert db.blocked_until(w.conn, "marketplace:clipster", now=w.now) is None, "SF5: marketplace stop has ended"
        assert_digest(w, {NOTICE_HANDLE}, [NOTICE_HANDLE, "yt1.clips"])

        if after_stage == "heavy":
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
        else:
            loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert len(handle_notices(w, NOTICE_HANDLE)) == 1, "SF5: notice is written once after stop ends"
        assert db.kv_get(w.conn, key) is not None

        # Repeated ticks after the stop ends never duplicate the notice.
        w.clock.set(w.now + timedelta(seconds=1))
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig1")
        assert len(handle_notices(w, NOTICE_HANDLE)) == 1, "SF5: no duplicate notice after stop ends"

        # A new stop starting after a notice was sent silences the digest again until lifted.
        re_stop = w.now + timedelta(minutes=1)
        w.clock.set(re_stop)
        w.env.seed.event("marketplace:clipster", re_stop, "login_required", "profile stopped again")
        assert db.blocked_until(w.conn, "marketplace:clipster", now=w.now) is not None
        assert_digest(w, set(), [NOTICE_HANDLE, "yt1.clips"])
    finally:
        w.conn.close()
