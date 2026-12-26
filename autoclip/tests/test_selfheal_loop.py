"""Self-heal inside the loop stages (SELF_IMPROVE.md 4.6, 4.7; acceptance 10 and 13 through the real stages).

Each stage is driven through its public function (call_stage, post_stage, submit_stage, join_stage, pick_heavy_job,
heavy_job, scout.run) with the external boundary replaced by a stub: the posting lane, the marketplace submit lane,
the join lane, the clip lane and scout adapters. The accounts are created relative to a fixed NOW and every call
passes `now`, so no test depends on the wall clock for pacing.
"""
from __future__ import annotations

import importlib
import json
import sys
import types
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import _patch_everywhere, pick_campaign, seed_ready_clip
from selfimprovekit import (EM_DASH, NOW, all_log_text, insert_signature, needs_you_text, read_bundle, sig_row)

STAGE_LOG_LINE = "self-heal: skipping lane {lane} (sig {sig}, status {status})"
SELECTOR_ERR = "Timeout 30000ms exceeded. waiting for selector \"button[aria-label='Share']\""


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env):
    created = iso(NOW - timedelta(days=12))
    return make_env([{"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": created},
                     {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": created}])


def rows(env, sql, *args):
    return [dict(r) for r in env.conn.execute(sql, args)]


def signatures(env):
    return rows(env, "SELECT * FROM fix_signatures ORDER BY first_seen")


def counters(env):
    """Everything the per-target failure and pacing machinery owns."""
    kv = rows(env, "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' OR key LIKE 'cooldown:%' "
                   "OR key LIKE 'post_attempts:%' OR key LIKE 'fail:%' ORDER BY key")
    return {"kv": kv, "clips": rows(env, "SELECT id, status FROM clips ORDER BY id"),
            "posts": rows(env, "SELECT id, status, error FROM posts ORDER BY id"),
            "submissions": rows(env, "SELECT id, status FROM submissions ORDER BY id")}


# ---------------------------------------------------------------------------------------------------------
# stubs for the external boundaries
# ---------------------------------------------------------------------------------------------------------
class PostStub:
    """Stands in for autoclip.post.post. `outcomes` are PostResult objects or exceptions, the last one repeats."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, cfg, platform, account_id, video_path, caption, hashtags, title=None, idempotency_key=None, **kw):
        self.calls.append({"platform": platform, "account_id": account_id, "key": idempotency_key})
        out = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if isinstance(out, BaseException):
            raise out
        return out


def post_result(status="failed_safe", error=None, evidence_dir=None, n=1):
    from autoclip.types import PostResult

    if status == "published":
        return PostResult(status="published", post_url=f"https://www.instagram.com/reel/OK{n}/", post_id=f"OK{n}",
                          verified_public=True, short_confirmed=True, evidence_dir=evidence_dir, error=None)
    return PostResult(status=status, post_url=None, post_id=None, verified_public=False, short_confirmed=False,
                      evidence_dir=evidence_dir, error=error)


def install_post(monkeypatch, *outcomes) -> PostStub:
    import autoclip.post as postmod

    stub = PostStub(*outcomes)
    _patch_everywhere(monkeypatch, postmod.post, stub)
    return stub


class SubmitStub:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[tuple] = []

    def __call__(self, conn, cfg, post_id, campaign_id):
        from autoclip.types import Submission

        self.calls.append((post_id, campaign_id))
        out = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if isinstance(out, BaseException):
            raise out
        status, ref = out
        return Submission(id=f"sub-{len(self.calls)}", post_id=str(post_id), campaign_id=campaign_id, status=status,
                          marketplace_ref=ref)


def install_submit(monkeypatch, *outcomes) -> SubmitStub:
    import autoclip.submit as submod

    stub = SubmitStub(*(outcomes or [("submitted", "mk-1")]))
    monkeypatch.setattr(submod, "submit", stub)
    return stub


def two_ready_clips(env, tmp_path, instagram=1):
    """One ready clip per platform (more instagram clips when a test needs several attempts: a clip that failed for
    an account is not offered to it again)."""
    pick_campaign(env, make_campaign(platforms=["instagram", "youtube"],
                                     cpm_by_platform={"instagram": 3.0, "youtube": 3.0}))
    paths = {}
    wanted = [("instagram", f"instagram{i}") for i in range(instagram)] + [("youtube", "youtube")]
    for platform, stem in wanted:
        p = tmp_path / f"{stem}.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        seed_ready_clip(env, path=p, platform=platform)
        paths[stem] = p
    return paths


def mute_lane(sh, env, lane, stage, message=SELECTOR_ERR, n=3):
    res = None
    for i in range(n):
        res = sh.capture(env.conn, env.cfg, stage, None, message=message, lane=lane, now=NOW + timedelta(minutes=i))
    assert res is not None and res.muted, "setup: the lane must be muted"
    return res.sig


# ---------------------------------------------------------------------------------------------------------
# harness sanity (these pass without any self-heal code and prove the stubs drive the real stages)
# ---------------------------------------------------------------------------------------------------------
def test_harness_post_stage_posts_through_the_stub(env, loop, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path)
    stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    out = loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    assert stub.calls and stub.calls[0]["account_id"] == "ig1" and out[0]["action"] == "post"


def test_harness_submit_stage_calls_the_submit_stub(env, loop, monkeypatch):
    env.seed.campaign(make_campaign(id="cr-1"))
    env.seed.post("ig1", NOW - timedelta(minutes=5), campaign_id="cr-1", post_url="https://www.instagram.com/reel/A1/")
    stub = install_submit(monkeypatch)
    out = loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert stub.calls and out[0]["action"] == "submit"


def test_harness_pick_heavy_job_joins_a_contentrewards_campaign(env, loop):
    env.seed.campaign(make_campaign(id="cr-1"))
    env.conn.execute("UPDATE campaigns SET score=50, status='open' WHERE id='cr-1'")
    env.conn.commit()
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job is not None and job[0] == "join" and job[1].id == "cr-1"


# ---------------------------------------------------------------------------------------------------------
# call_stage: which stages are captured (AC10 through the loop)
# ---------------------------------------------------------------------------------------------------------
def stage_module(monkeypatch, fn, name="fake_stage_module"):
    mod = types.ModuleType(name)
    mod.fn = fn
    monkeypatch.setitem(sys.modules, name, mod)
    return name


def explode(exc):
    def fn(*a, **k):
        raise exc

    return fn


@pytest.mark.parametrize("stage, captured_as", [("scout", "scout"), ("clip", "render"), ("join", "join"), ("submit", "submit")])
def test_a_failing_stage_call_is_captured_under_its_stage_name(env, loop, monkeypatch, stage, captured_as):
    name = stage_module(monkeypatch, explode(TypeError("expected string, got NoneType")))
    assert loop.call_stage(env.cfg, stage, name, "fn") == (False, None)
    (row,) = signatures(env)
    assert row["stage"] == captured_as and row["count"] == 1 and row["status"] == "open"
    assert row["classification"] == "unknown"
    if captured_as == "render":
        assert row["lane"] == "render"


@pytest.mark.parametrize("stage", ["fetch", "track"])
def test_fetch_and_track_failures_are_not_captured(env, loop, monkeypatch, stage):
    name = stage_module(monkeypatch, explode(TypeError("expected string, got NoneType")))
    assert loop.call_stage(env.cfg, stage, name, "fn") == (False, None)
    assert signatures(env) == []


@pytest.mark.parametrize("exc", [RuntimeError("login_required: the session is gone"),
                                 RuntimeError("captcha challenge on the page"),
                                 ConnectionError("connection reset by peer"),
                                 RuntimeError("profile busy: Chrome has the profile open"),
                                 OSError("No space left on device"),
                                 ModuleNotFoundError("No module named 'patchright'")],
                         ids=["login", "captcha", "connection", "profile_busy", "disk", "module"])
def test_blocked_transient_and_environment_failures_are_not_captured(env, loop, monkeypatch, exc):
    name = stage_module(monkeypatch, explode(exc))
    assert loop.call_stage(env.cfg, "scout", name, "fn") == (False, None)
    assert signatures(env) == []


def test_call_stage_keeps_its_return_values_and_stage_errors(env, loop, monkeypatch):
    name = stage_module(monkeypatch, lambda *a, **k: ["fine"])
    assert loop.call_stage(env.cfg, "scout", name, "fn") == (True, ["fine"])
    bad = stage_module(monkeypatch, explode(TypeError("boom")), "fake_stage_two")
    assert loop.call_stage(env.cfg, "scout", bad, "fn") == (False, None)
    assert "TypeError" in loop.STAGE_ERRORS["scout"]


def test_a_missing_stage_module_is_not_captured(env, loop):
    assert loop.call_stage(env.cfg, "scout", "no_such_module_anywhere", "fn") == (False, None)
    assert signatures(env) == []


def test_a_capture_that_blows_up_never_changes_the_stage_result(env, loop, sh, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full while writing the bundle")

    monkeypatch.setattr(sh, "capture", boom)
    name = stage_module(monkeypatch, explode(TypeError("expected string")))
    assert loop.call_stage(env.cfg, "scout", name, "fn") == (False, None)
    assert "TypeError" in loop.STAGE_ERRORS["scout"]


def test_the_same_failure_three_times_mutes_the_lane_and_tells_the_owner_once(env, loop, sh, monkeypatch):
    name = stage_module(monkeypatch, explode(TypeError("expected string, got NoneType")))
    for _ in range(3):
        loop.call_stage(env.cfg, "clip", name, "fn")
    (row,) = signatures(env)
    assert row["count"] == 3 and row["status"] == "muted" and sh.lane_muted(env.conn, "render") == row["sig"]
    assert needs_you_text(env.cfg).count("stopped after 3 identical failures") == 1
    assert EM_DASH not in needs_you_text(env.cfg) + all_log_text(env.cfg)


def test_a_success_in_between_does_not_reset_the_count(env, loop, monkeypatch):
    bad = stage_module(monkeypatch, explode(TypeError("expected string, got NoneType")), "stage_bad")
    good = stage_module(monkeypatch, lambda *a, **k: [], "stage_good")
    loop.call_stage(env.cfg, "clip", bad, "fn")
    loop.call_stage(env.cfg, "clip", good, "fn")
    loop.call_stage(env.cfg, "clip", bad, "fn")
    assert signatures(env)[0]["count"] == 2


# ---------------------------------------------------------------------------------------------------------
# post_stage
# ---------------------------------------------------------------------------------------------------------
def test_a_failed_safe_selector_error_is_captured_once_with_ids_only_context(env, loop, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path)
    install_post(monkeypatch, post_result("failed_safe", SELECTOR_ERR))
    out = loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    assert out[0]["action"] == "post" and out[0]["status"] == "failed_safe"
    (row,) = signatures(env)
    assert row["stage"] == "post" and row["lane"] == "post:instagram" and row["count"] == 1
    assert row["classification"] == "selector"
    bundle = read_bundle(rows(env, "SELECT path FROM fix_bundles")[0]["path"])
    assert bundle["context"].get("account_id") == "ig1" and bundle["context"].get("platform") == "instagram"
    assert all(isinstance(v, (str, int)) for v in bundle["context"].values())
    assert not [v for v in bundle["context"].values() if isinstance(v, str) and ("http" in v or "?" in v)]


def test_the_existing_failure_handling_is_unchanged_by_the_capture(env, loop, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path)
    install_post(monkeypatch, post_result("failed_safe", SELECTOR_ERR))
    loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    c = counters(env)
    assert {"key": "consec_fail:ig1", "value": "1"} in c["kv"] and any(k["key"].startswith("post_attempts:") and k["value"] == "1" for k in c["kv"])
    assert [p["status"] for p in c["posts"]] == ["failed_safe"] and "ready" in {x["status"] for x in c["clips"]}


def test_the_evidence_of_a_failed_post_goes_into_the_bundle(env, loop, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path)
    ev = tmp_path / "evidence"
    ev.mkdir()
    (ev / "page.html").write_text("<html><body><button>Share</button></body></html>", encoding="utf-8")
    install_post(monkeypatch, post_result("failed_safe", SELECTOR_ERR, evidence_dir=str(ev)))
    loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    bundle = read_bundle(rows(env, "SELECT path FROM fix_bundles")[0]["path"])
    assert bundle["page_html"] is not None
    assert "Share" in (env.cfg.home / "fixes" / bundle["page_html"]).read_text(encoding="utf-8")


def test_a_raising_post_is_unknown_as_before_and_is_captured(env, loop, monkeypatch, tmp_path):
    from autoclip.post.browser import StepError

    two_ready_clips(env, tmp_path)
    install_post(monkeypatch, StepError(SELECTOR_ERR))
    out = loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    assert out[0]["status"] == "unknown"
    assert counters(env)["posts"][0]["status"] == "unknown"
    (row,) = signatures(env)
    assert row["lane"] == "post:instagram" and row["classification"] == "selector"


@pytest.mark.parametrize("error", ["profile busy: Chrome has the profile open", "login_required",
                                   "action_block: we restrict certain activity", "checkpoint page after the click",
                                   "connection reset by peer 503"])
def test_profile_busy_and_block_errors_are_not_captured(env, loop, monkeypatch, tmp_path, error):
    two_ready_clips(env, tmp_path)
    install_post(monkeypatch, post_result("failed_safe", error))
    loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    assert signatures(env) == []


def test_three_identical_post_failures_mute_the_post_lane_for_that_platform(env, loop, sh, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path, instagram=3)
    stub = install_post(monkeypatch, post_result("failed_safe", SELECTOR_ERR))
    for i in range(3):
        loop.post_stage(env.conn, env.cfg, now=NOW + timedelta(minutes=10 * i), account_id="ig1")
    (row,) = signatures(env)
    assert row["count"] == 3 and row["status"] == "muted"
    assert sh.lane_muted(env.conn, "post:instagram") == row["sig"] and sh.lane_muted(env.conn, "post:youtube") is None
    assert len(stub.calls) == 3
    assert needs_you_text(env.cfg).count("autoclip fixes run --sig " + row["sig"]) == 1


def test_a_muted_lane_skips_its_accounts_without_touching_any_counter(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    sig = mute_lane(sh, env, "post:instagram", "post")
    stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    before = counters(env)
    out = loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert out == [{"action": "skip", "account": "ig1", "reason": f"self-heal lane muted ({sig})"}]
    assert stub.calls == [] and counters(env) == before


def test_other_platforms_keep_posting_while_one_lane_is_muted(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    mute_lane(sh, env, "post:instagram", "post")
    stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    out = loop.post_stage(env.conn, env.cfg, now=clock.now())
    assert out[0]["action"] == "post" and out[0]["account"] == "yt1"
    assert [c["account_id"] for c in stub.calls] == ["yt1"]
    ig_clip = rows(env, "SELECT status FROM clips WHERE path LIKE '%instagram0.mp4'")[0]["status"]
    assert ig_clip == "ready"


def test_a_clip_chosen_by_hand_is_skipped_too(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    sig = mute_lane(sh, env, "post:instagram", "post")
    clip_id = rows(env, "SELECT id FROM clips WHERE path LIKE '%instagram0.mp4'")[0]["id"]
    stub = install_post(monkeypatch, post_result("published"))
    out = loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1", clip_id=str(clip_id))
    assert out[0]["action"] == "skip" and sig in out[0]["reason"] and stub.calls == []


def test_the_skip_is_logged_at_most_once_per_hour_per_lane(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    sig = mute_lane(sh, env, "post:instagram", "post")
    line = STAGE_LOG_LINE.format(lane="post:instagram", sig=sig, status="muted")
    for minutes in (0, 5, 30, 59):
        clock.set(NOW + timedelta(minutes=minutes))
        loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert all_log_text(env.cfg).count(line) == 1
    clock.set(NOW + timedelta(minutes=61))
    loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert all_log_text(env.cfg).count(line) == 2


def test_an_unmuted_lane_posts_again(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    sig = mute_lane(sh, env, "post:instagram", "post")
    stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    assert loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")[0]["action"] == "skip"
    sh.unmute(env.conn, sig)
    assert loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")[0]["action"] == "post"
    assert len(stub.calls) == 1


@pytest.mark.parametrize("status", ["fixing", "ready", "fix_failed", "needs_owner", "promoted"])
def test_every_muting_status_skips_the_lane(env, loop, sh, monkeypatch, tmp_path, status):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    insert_signature(env.conn, "abcdef123456", status=status, lane="post:instagram", stage="post", muted_at=NOW)
    stub = install_post(monkeypatch, post_result("published"))
    out = loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert out[0]["action"] == "skip" and "abcdef123456" in out[0]["reason"] and stub.calls == []


@pytest.mark.parametrize("status", ["open", "pending_verify", "verified", "regressed"])
def test_the_other_statuses_do_not_skip_the_lane(env, loop, sh, monkeypatch, tmp_path, status):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    insert_signature(env.conn, "abcdef123456", status=status, lane="post:instagram", stage="post")
    stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    out = loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert out[0]["action"] == "post" and len(stub.calls) == 1


def test_a_first_success_after_a_pickup_verifies_the_fix(env, loop, sh, monkeypatch, tmp_path):
    clock = FakeClock(NOW).install(monkeypatch)
    two_ready_clips(env, tmp_path)
    insert_signature(env.conn, "abcdef123456", status="pending_verify", lane="post:instagram", stage="post")
    install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    loop.post_stage(env.conn, env.cfg, now=clock.now(), account_id="ig1")
    assert sig_row(env.conn, "abcdef123456")["status"] == "verified"


def test_a_failed_post_does_not_verify_a_pending_fix(env, loop, monkeypatch, tmp_path):
    two_ready_clips(env, tmp_path)
    insert_signature(env.conn, "abcdef123456", status="pending_verify", lane="post:instagram", stage="post")
    install_post(monkeypatch, post_result("failed_safe", "button not found on page"))
    loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig1")
    assert sig_row(env.conn, "abcdef123456")["status"] in ("pending_verify", "regressed")


# ---------------------------------------------------------------------------------------------------------
# submit_stage
# ---------------------------------------------------------------------------------------------------------
def seed_two_sources(env):
    env.seed.campaign(make_campaign(id="cr-1", source="contentrewards"))
    env.seed.campaign(make_campaign(id="cr-2", source="whop", title="Other source"))
    p1 = env.seed.post("ig1", NOW - timedelta(minutes=5), campaign_id="cr-1", key="k1",
                       post_url="https://www.instagram.com/reel/A1/")
    p2 = env.seed.post("ig1", NOW - timedelta(minutes=4), campaign_id="cr-2", key="k2",
                       post_url="https://www.instagram.com/reel/A2/")
    return p1, p2


def test_a_submit_that_raises_is_captured_under_the_posts_source(env, loop, monkeypatch):
    seed_two_sources(env)
    install_submit(monkeypatch, TypeError("expected string, got NoneType"))
    out = loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert out[0]["action"] == "error"
    (row,) = signatures(env)
    assert row["stage"] == "submit" and row["lane"] == "submit:contentrewards" and row["count"] == 1


@pytest.mark.parametrize("status", ["failed_safe", "not_ready"])
def test_a_non_block_submit_failure_is_captured(env, loop, monkeypatch, status):
    seed_two_sources(env)
    install_submit(monkeypatch, (status, "submit button not found on page"))
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    (row,) = signatures(env)
    assert row["stage"] == "submit" and row["lane"] == "submit:contentrewards" and row["count"] == 1


@pytest.mark.parametrize("status, ref", [("failed_safe", "captcha shown on the marketplace"),
                                         ("failed_safe", "login_required"), ("paused", "PAUSE file present")])
def test_a_block_like_or_paused_submit_result_is_not_captured(env, loop, monkeypatch, status, ref):
    seed_two_sources(env)
    install_submit(monkeypatch, (status, ref))
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert signatures(env) == []


def test_a_submit_failure_is_counted_once_not_twice(env, loop, monkeypatch):
    seed_two_sources(env)
    install_submit(monkeypatch, ("failed_safe", "submit button not found on page"))
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert signatures(env)[0]["count"] == 1


def test_a_muted_source_is_skipped_and_the_next_source_still_submits(env, loop, sh, monkeypatch):
    import autoclip.submit as submod

    p1, p2 = seed_two_sources(env)
    mute_lane(sh, env, "submit:contentrewards", "submit")
    monkeypatch.setattr(submod, "can_submit", lambda source: str(source).strip().lower() in ("contentrewards", "whop"))
    stub = install_submit(monkeypatch)
    out = loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert [c[0] for c in stub.calls] == [p2] and out[0]["post"] == p2
    assert rows(env, "SELECT * FROM submissions WHERE post_id=?", p1) == []
    assert not [k for k in rows(env, "SELECT key FROM kv") if k["key"].endswith(f":{p1}")], "no retry bookkeeping for the muted post"


def test_a_muted_source_with_nothing_else_to_do_calls_nothing(env, loop, sh, monkeypatch):
    p1, _ = seed_two_sources(env)
    env.conn.execute("DELETE FROM posts WHERE id != ?", (p1,))
    env.conn.commit()
    mute_lane(sh, env, "submit:contentrewards", "submit")
    stub = install_submit(monkeypatch)
    before = counters(env)
    assert loop.submit_stage(env.conn, env.cfg, now=NOW) == []
    assert stub.calls == [] and counters(env) == before


def test_the_thirty_minute_expiry_still_runs_for_a_muted_source(env, loop, sh, monkeypatch):
    env.seed.campaign(make_campaign(id="cr-1", source="contentrewards"))
    old = env.seed.post("ig1", NOW - timedelta(minutes=45), campaign_id="cr-1", post_url="https://www.instagram.com/reel/OLD/")
    mute_lane(sh, env, "submit:contentrewards", "submit")
    stub = install_submit(monkeypatch)
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    sub = rows(env, "SELECT status FROM submissions WHERE post_id=?", old)
    assert [s["status"] for s in sub] == ["expired"] and stub.calls == []


def test_a_successful_submit_verifies_a_pending_fix_for_its_source(env, loop, monkeypatch):
    seed_two_sources(env)
    insert_signature(env.conn, "abcdef123456", status="pending_verify", lane="submit:contentrewards", stage="submit")
    insert_signature(env.conn, "fedcba654321", status="pending_verify", lane="submit:whop", stage="submit")
    install_submit(monkeypatch)
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert sig_row(env.conn, "abcdef123456")["status"] == "verified"
    assert sig_row(env.conn, "fedcba654321")["status"] == "pending_verify", "the other source's lane saw no success"


# ---------------------------------------------------------------------------------------------------------
# join_stage and the heavy job picker
# ---------------------------------------------------------------------------------------------------------
def install_join(monkeypatch, *outcomes):
    import autoclip.submit.contentrewards as cr

    state = {"calls": 0}

    def join_campaign(url, *a, **k):
        state["calls"] += 1
        out = outcomes[min(state["calls"] - 1, len(outcomes) - 1)]
        if isinstance(out, BaseException):
            raise out
        status, detail = out
        return SimpleNamespace(status=status, footage_urls=[], detail=detail)

    monkeypatch.setattr(cr, "join_campaign", join_campaign)
    return state


def picked(env, cid="cr-1", **over):
    env.seed.campaign(make_campaign(id=cid, **over))
    env.conn.execute("UPDATE campaigns SET status='picked', score=50 WHERE id=?", (cid,))
    env.conn.commit()


def test_a_join_that_raises_is_captured_once_under_its_source(env, loop, monkeypatch):
    picked(env)
    install_join(monkeypatch, TypeError("expected string, got NoneType"))
    loop.join_stage(env.conn, env.cfg, "cr-1")
    (row,) = signatures(env)
    assert row["stage"] == "join" and row["lane"] == "join:contentrewards" and row["count"] == 1


def test_a_join_that_comes_back_failed_is_captured(env, loop, monkeypatch):
    picked(env)
    install_join(monkeypatch, ("failed_safe", "could not find the Join button on the campaign page"))
    loop.join_stage(env.conn, env.cfg, "cr-1")
    (row,) = signatures(env)
    assert row["stage"] == "join" and row["lane"] == "join:contentrewards" and row["count"] == 1


@pytest.mark.parametrize("status, detail", [("blocked", "captcha"), ("paused", "PAUSE file"),
                                            ("failed_safe", "login_required")])
def test_a_blocked_or_paused_join_is_not_captured(env, loop, monkeypatch, status, detail):
    picked(env)
    install_join(monkeypatch, (status, detail))
    loop.join_stage(env.conn, env.cfg, "cr-1")
    assert signatures(env) == []


def test_a_clean_join_verifies_a_pending_fix_on_its_lane(env, loop, monkeypatch):
    picked(env)
    insert_signature(env.conn, "abcdef123456", status="pending_verify", lane="join:contentrewards", stage="join")
    install_join(monkeypatch, ("joined", ""))
    loop.join_stage(env.conn, env.cfg, "cr-1")
    assert sig_row(env.conn, "abcdef123456")["status"] == "verified"


def test_a_muted_join_lane_is_not_picked_but_other_sources_still_are(env, loop, sh):
    env.seed.campaign(make_campaign(id="cr-1", source="contentrewards"))
    env.seed.campaign(make_campaign(id="cr-2", source="whop", title="Other source"))
    env.conn.execute("UPDATE campaigns SET status='open', score=50 WHERE id='cr-1'")
    env.conn.execute("UPDATE campaigns SET status='open', score=40 WHERE id='cr-2'")
    env.conn.commit()
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW)[1].id == "cr-1"
    mute_lane(sh, env, "join:contentrewards", "join")
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job is not None and job[1].id == "cr-2", "only the muted source is held back"
    before = counters(env)
    loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert counters(env) == before


def test_a_muted_join_lane_with_nothing_else_picks_nothing(env, loop, sh):
    env.seed.campaign(make_campaign(id="cr-1"))
    env.conn.execute("UPDATE campaigns SET status='open', score=50 WHERE id='cr-1'")
    env.conn.commit()
    mute_lane(sh, env, "join:contentrewards", "join")
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW) is None


def joined_with_source(env, tmp_path, cid="cr-1"):
    env.seed.campaign(make_campaign(id=cid))
    env.seed.clip(cid, str(tmp_path / "x.mp4"))
    env.conn.execute("DELETE FROM clips")
    env.conn.execute("UPDATE campaigns SET status='joined', score=50 WHERE id=?", (cid,))
    env.conn.commit()


def test_a_clip_job_is_picked_until_the_render_lane_is_muted(env, loop, sh, tmp_path):
    joined_with_source(env, tmp_path)
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW)[0] == "clip"
    mute_lane(sh, env, "render", "render", message="publikclip failed: render crashed in the hook stage")
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW) is None


def test_a_failing_clip_run_is_captured_as_render_and_the_old_counters_still_move(env, loop, monkeypatch, tmp_path):
    joined_with_source(env, tmp_path)
    FakeClock(NOW).install(monkeypatch)  # heavy_job reads the clock; the campaign ends on 2026-12-06
    import autoclip.clip as clipmod

    monkeypatch.setattr(clipmod, "run", explode(RuntimeError("publikclip failed (exit 1): render crashed")))
    out = loop.heavy_job(env.cfg)
    assert "failed" in out
    (row,) = signatures(env)
    assert row["stage"] == "render" and row["lane"] == "render" and row["count"] == 1
    assert [k for k in rows(env, "SELECT key, value FROM kv WHERE key LIKE 'fail:clip:%'")][0]["value"] == "1"


# ---------------------------------------------------------------------------------------------------------
# scout
# ---------------------------------------------------------------------------------------------------------
class Adapter:
    def __init__(self, name, error=None):
        self.name, self.error, self.fetches = name, error, 0

    def fetch(self, ctx):
        self.fetches += 1
        if self.error is not None:
            raise self.error
        return []


def run_scout(env, adapters, now=NOW):
    from autoclip import scout

    client = SimpleNamespace(request_count=0, close=lambda: None)
    return scout.run(env.conn, env.cfg, adapters=adapters, client=client, now=now)


def test_a_failing_adapter_is_captured_under_its_name_and_the_others_still_run(env):
    bad, good = Adapter("alpha", TypeError("expected string, got NoneType")), Adapter("beta")
    run_scout(env, [bad, good])
    (row,) = signatures(env)
    assert row["stage"] == "scout" and row["lane"] == "scout:alpha" and row["count"] == 1
    assert good.fetches == 1


def test_an_adapter_that_is_blocked_is_not_captured(env):
    run_scout(env, [Adapter("alpha", RuntimeError("captcha challenge")), Adapter("beta", ConnectionError("reset"))])
    assert signatures(env) == []


def test_a_muted_adapter_is_skipped_and_its_neighbour_still_runs(env, sh):
    bad, good = Adapter("alpha", TypeError("expected string, got NoneType")), Adapter("beta")
    for _ in range(3):
        run_scout(env, [bad, good])
    assert bad.fetches == 3 and good.fetches == 3
    (row,) = signatures(env)
    assert row["status"] == "muted" and sh.lane_muted(env.conn, "scout:alpha") == row["sig"]
    run_scout(env, [bad, good])
    assert bad.fetches == 3, "the muted adapter was not fetched"
    assert good.fetches == 4


def test_an_adapter_that_returns_verifies_a_pending_fix(env):
    insert_signature(env.conn, "abcdef123456", status="pending_verify", lane="scout:beta", stage="scout")
    insert_signature(env.conn, "fedcba654321", status="pending_verify", lane="scout:alpha", stage="scout")
    run_scout(env, [Adapter("alpha", TypeError("expected string")), Adapter("beta")])
    assert sig_row(env.conn, "abcdef123456")["status"] == "verified"
    assert sig_row(env.conn, "fedcba654321")["status"] != "verified", "an adapter that raised is not a success"


# ---------------------------------------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------------------------------------
def test_the_loop_command_syncs_once_before_it_starts(env, sh, monkeypatch):
    from autoclip import cli
    from loopkit import neutralize_stages

    neutralize_stages(monkeypatch)
    seen = []
    monkeypatch.setattr(sh, "sync_repos", lambda cfg, conn=None, **k: seen.append("sync") or [])
    from autoclip import loop

    real_run = loop.run
    monkeypatch.setattr(loop, "run", lambda *a, **k: seen.append("loop") or real_run(*a, **k))
    try:
        cli.main(["--home", str(env.home), "loop", "--once"])
    except SystemExit:
        pass
    assert seen[:2] == ["sync", "loop"] and seen.count("sync") == 1


def test_fixes_sync_prints_what_the_sync_did(env, sh, monkeypatch, capsys):
    from autoclip import cli

    result = [{"repo": "autoclip", "action": "up_to_date", "from_sha": "a" * 40, "to_sha": "a" * 40, "reason": "",
               "picked_up": []}]
    monkeypatch.setattr(sh, "sync_repos", lambda cfg, conn=None, **k: result)
    try:
        code = cli.main(["--home", str(env.home), "fixes", "sync"])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out
    assert code in (0, None) and "autoclip" in out and "up_to_date" in out and EM_DASH not in out
