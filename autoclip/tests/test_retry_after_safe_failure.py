"""A safe failure does not use a clip up (spec: retry-spec.md). Written from the spec and the public surface only.

Live evidence: four ready clips each had one Instagram attempt that ended `failed_safe` (nothing was uploaded), and
afterwards `autoclip post --account ig_music --dry-run` said "no eligible clip: no ready clips left, clips ran out".

What is under test, through public calls only:
  autoclip.loop.post_stage(conn, cfg, now=None, account_id=None, clip_id=None, dry_run=False) -> list[dict]
  CLI: `autoclip --home H post --account X --dry-run` (one JSON object per line)

Conventions (same as test_selfheal_loop.py, whose stub and helpers are reused by import):
  * `autoclip.post.post` is replaced by a stub that records the clip path it was handed and answers a scripted
    PostResult. Failures are produced by running the real post_stage, so the real rows and kv counters appear;
    rows of other statuses are seeded with the Seeder.
  * Time is the movable FakeClock (loopclock.py) set to NOW plus a number of minutes; every call also passes `now`.
  * The wait reason is the exact text of the spec: "waiting 10 min after a failed attempt" (matched as a substring
    of the idle reason in the `reason` field of the skip result).

Not covered, because the spec leaves it open: the exact text of the 3-hour cooldown reason and of the "clip used up"
reason (both are only asserted to be a skip that does not call post), and what `retry_after:<account>` holds exactly
(only that it exists after a safe failure and is absent after a "profile busy" one).
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import _patch_everywhere, pick_campaign, seed_ready_clip
from selfimprovekit import NOW
from test_selfheal_loop import install_submit, loop, post_result, rows  # noqa: F401  (loop is a pytest fixture there)

WAIT = "waiting 10 min after a failed attempt"
BUSY = "profile busy: Chrome has the profile open"
# Not a selector error: three identical selector errors would mute the post lane (self-heal) and confound the
# attempt and cooldown tests. A plain network failure is neither captured by self-heal nor a "profile busy".
PAGE_ERR = "connection reset by peer 503"


# ----------------------------------------------------------------------------------------------------------------
# world
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def env(make_env):
    created = iso(NOW - timedelta(days=12))
    return make_env([{"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": created},
                     {"id": "ig2", "platform": "instagram", "niche": "podcasts", "created_at": created},
                     {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": created}])


@pytest.fixture
def clock(monkeypatch):
    return FakeClock(NOW).install(monkeypatch)


class Stub:
    """autoclip.post.post: records (account, platform, video path, key); answers the scripted outcomes (last repeats)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, cfg, platform, account_id, video_path, caption, hashtags, title=None, idempotency_key=None, **kw):
        self.calls.append({"platform": platform, "account": account_id, "path": str(video_path), "key": idempotency_key})
        out = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if isinstance(out, BaseException):
            raise out
        return out


def install(monkeypatch, *outcomes) -> Stub:
    import autoclip.post as postmod

    stub = Stub(*outcomes)
    _patch_everywhere(monkeypatch, postmod.post, stub)
    return stub


def fails(error=PAGE_ERR):
    return post_result("failed_safe", error)


def make_clips(env, tmp_path, n: int, platform: str = "instagram") -> list[int]:
    """n ready clips (best platform instagram unless given) of one picked campaign that accepts instagram and youtube."""
    pick_campaign(env, make_campaign(platforms=["instagram", "youtube"],
                                     cpm_by_platform={"instagram": 3.0, "youtube": 3.0}))
    ids = []
    for i in range(n):
        p = tmp_path / f"clip{i}.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        ids.append(seed_ready_clip(env, path=p, platform=platform))
    return ids


def at(clock, minutes: float):
    clock.set(NOW + timedelta(minutes=minutes))
    return clock.now()


def step(env, loop, clock, minutes: float, account: str = "ig1", **kw) -> dict:
    """One post_stage call for `account` at NOW + minutes. Returns the first result dict."""
    out = loop.post_stage(env.conn, env.cfg, now=at(clock, minutes), account_id=account, **kw)
    assert out, "post_stage returned nothing for the account"
    return out[0]


def is_post(res: dict) -> bool:
    return res.get("action") in ("post", "would_post")


def reason(res: dict) -> str:
    return str(res.get("reason") or "")


def path_of(env, clip_id) -> str:
    return rows(env, "SELECT path FROM clips WHERE id=?", clip_id)[0]["path"]


def kv(env, key):
    r = rows(env, "SELECT value FROM kv WHERE key=?", key)
    return r[0]["value"] if r else None


def seed_row(
    env,
    clip_id,
    status: str,
    account: str = "ig1",
    platform: str = "instagram",
    minutes_ago: int = 60,
    *,
    with_posted_at: bool | None = None,
):
    n = rows(env, "SELECT COUNT(*) AS n FROM posts")[0]["n"]
    kwargs = {}
    if status == "published":
        kwargs = dict(post_url=f"https://www.instagram.com/reel/SEED{n}/", post_id=f"SEED{n}")
    pid = env.seed.post(account, NOW - timedelta(minutes=minutes_ago), platform=platform, status=status,
                        video_path=path_of(env, clip_id), key=f"seed-{status}-{n}", **kwargs)
    has_posted_at = (status != "failed_safe") if with_posted_at is None else with_posted_at
    if not has_posted_at:
        env.conn.execute("UPDATE posts SET posted_at=NULL WHERE id=?", (pid,))
        env.conn.commit()


# ================================================================================================================
# 1. the clip is picked again after 10 minutes, not before
# ================================================================================================================
def test_a_clip_with_one_failed_safe_row_is_picked_again_after_ten_minutes(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails(), post_result("published"))
    install_submit(monkeypatch)

    first = step(env, loop, clock, 0)
    assert first["action"] == "post" and first["status"] == "failed_safe"
    again = step(env, loop, clock, 10.5)
    assert is_post(again) and again.get("clip") == clip, f"the same clip must be offered again: {again}"
    assert len(stub.calls) == 2
    assert stub.calls[0]["path"] == stub.calls[1]["path"] == path_of(env, clip)
    assert again["status"] == "published", "the retry's own result is the published one"
    # one posts row per idempotency key: the retry reuses it, moving it from failed_safe to published
    post_rows = rows(env, "SELECT status FROM posts WHERE clip_id=?", str(clip))
    assert [r["status"] for r in post_rows] == ["published"]


@pytest.mark.parametrize("minutes", [0.5, 5, 9, 9.9])
def test_before_ten_minutes_the_account_waits_and_says_so(env, loop, clock, monkeypatch, tmp_path, minutes):
    make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails())
    step(env, loop, clock, 0)
    res = step(env, loop, clock, minutes)
    assert res["action"] == "skip" and WAIT in reason(res), res
    assert len(stub.calls) == 1, "nothing may be attempted during the wait"


def test_the_wait_applies_to_any_clip_not_only_the_one_that_failed(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 3)
    stub = install(monkeypatch, fails())
    step(env, loop, clock, 0)
    res = step(env, loop, clock, 5)
    assert res["action"] == "skip" and WAIT in reason(res), res
    assert len(stub.calls) == 1, "two fresh clips were ready and still nothing may be tried inside the wait"


def test_a_safe_failure_stores_the_time_the_account_may_retry_in_kv(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 1)
    install(monkeypatch, fails())
    assert kv(env, "retry_after:ig1") is None
    step(env, loop, clock, 0)
    assert kv(env, "retry_after:ig1"), "kv retry_after:<account> must hold the time after a failed_safe attempt"


# ================================================================================================================
# 2. rows that still block the clip on that platform
# ================================================================================================================
BLOCKING_STATUSES = ["published", "unknown", "pending", "lost"]
LONG_AGO = 3 * 24 * 60  # minutes: far outside any pacing window or daily plan, so no rule about recent posts applies


def blocking_row_world(env, tmp_path, status: str, *, with_posted_at: bool | None = None) -> int:
    """One ready clip with one posts row of `status` on the platform, set up so that ONLY the clip-level rule
    (a row on this platform that is not failed_safe uses the clip up) can keep the clip from ig1:
      * the row belongs to ig2, so ig1's own pacing, retry wait and "unresolved unknown post" cannot apply to ig1;
      * the row was made three days ago, so no pacing window or daily cap counts it;
      * the clip has no perceptual hash, so the "same video as one already posted" rule cannot match the clip to
        its own row (a posted row makes a clip with a hash look like a duplicate of itself)."""
    (clip,) = make_clips(env, tmp_path, 1)
    row = rows(env, "SELECT json FROM clips WHERE id=?", clip)[0]["json"]
    payload = json.loads(row)
    payload["phash"] = ""
    env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), clip))
    env.conn.commit()
    seed_row(env, clip, status, account="ig2", minutes_ago=LONG_AGO, with_posted_at=with_posted_at)
    return clip


def test_control_a_failed_safe_row_in_the_same_position_is_offered_to_the_account(env, loop, clock, monkeypatch, tmp_path):
    # Control of test_a_clip_whose_row_on_the_platform_is_not_failed_safe_is_not_picked: the identical world for
    # every status, with the row failed_safe. If this does not offer the clip, the paired cases prove nothing.
    clip = blocking_row_world(env, tmp_path, "failed_safe")
    stub = install(monkeypatch, post_result("published"))
    res = step(env, loop, clock, 11, dry_run=True)
    assert res["action"] == "would_post" and res.get("clip") == clip, res
    assert stub.calls == []


def test_a_failed_safe_row_with_posted_at_keeps_blocking_the_clip(env, loop, clock, monkeypatch, tmp_path):
    # PS3: posted_at marks the final press, so a failed_safe row WITH posted_at may already be out
    # and must keep blocking the clip even though an unstamped failed_safe row is offered above.
    blocking_row_world(env, tmp_path, "failed_safe", with_posted_at=True)
    stub = install(monkeypatch, post_result("published"))
    res = step(env, loop, clock, 11, dry_run=True)
    assert res["action"] == "skip", res
    why = reason(res)
    assert "clips ran out" in why, f"a failed_safe row with posted_at must keep the clip out of the pool: {why}"
    for other in ("pacing", "unresolved", WAIT, "duplicate", "cooling", "blocked", "outside active hours"):
        assert other not in why, f"blocked by unexpected rule '{other}': {why}"
    assert stub.calls == []


@pytest.mark.parametrize("status", BLOCKING_STATUSES)
def test_a_clip_whose_row_on_the_platform_is_not_failed_safe_is_not_picked(env, loop, clock, monkeypatch, tmp_path, status):
    blocking_row_world(env, tmp_path, status)
    stub = install(monkeypatch, post_result("published"))
    res = step(env, loop, clock, 11, dry_run=True)
    assert res["action"] == "skip", res
    why = reason(res)
    assert "clips ran out" in why, f"the clip must be out of the pool, not held back by another rule: {why}"
    for other in ("pacing", "unresolved", WAIT, "duplicate", "cooling", "blocked", "outside active hours"):
        assert other not in why, f"a {status} row must be refused by the clip rule, not by '{other}': {why}"
    assert stub.calls == [], f"a {status} row means the clip may already be on the platform"


def test_a_failed_safe_row_of_another_account_on_the_platform_does_not_block_the_clip(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    seed_row(env, clip, "failed_safe", account="ig2")
    install(monkeypatch, post_result("published"))
    res = step(env, loop, clock, 0, dry_run=True)
    assert is_post(res) and res.get("clip") == clip, res


def test_a_failed_safe_row_next_to_a_published_one_still_blocks_the_clip(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    seed_row(env, clip, "failed_safe", minutes_ago=90)
    seed_row(env, clip, "published", minutes_ago=60)
    stub = install(monkeypatch, post_result("published"))
    res = step(env, loop, clock, 11)
    assert res["action"] == "skip" and stub.calls == []


def test_a_clip_whose_only_row_is_failed_safe_is_eligible_again_without_any_kv_state(env, loop, clock, monkeypatch, tmp_path):
    # The live case: a failed_safe row from an earlier run, no retry_after kv, no attempt counter.
    (clip,) = make_clips(env, tmp_path, 1)
    seed_row(env, clip, "failed_safe", minutes_ago=600)
    stub = install(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    res = step(env, loop, clock, 0, dry_run=True)
    assert is_post(res) and res.get("clip") == clip, f"a clip with only a failed_safe row must be eligible: {res}"
    assert stub.calls == [], "a dry run never posts"


# ================================================================================================================
# 3. at most three attempts per (clip, account)
# ================================================================================================================
def test_three_failed_safe_attempts_then_the_fourth_gives_up(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails())
    for minutes in (0, 11, 22):
        res = step(env, loop, clock, minutes)
        assert res["action"] == "post" and res["status"] == "failed_safe", (minutes, res)
    assert len(stub.calls) == 3
    assert kv(env, f"post_attempts:{clip}:ig1") == "3"
    # long after the 10 minute wait and the 3 hour cooldown: the clip is used up for this account
    res = step(env, loop, clock, 22 + 4 * 60)
    assert not is_post(res), res
    assert len(stub.calls) == 3, "a fourth attempt must never be made for the same clip and account"


def test_two_attempts_leave_the_clip_eligible_for_a_third(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails(), fails(), post_result("published"))
    install_submit(monkeypatch)
    step(env, loop, clock, 0)
    step(env, loop, clock, 11)
    third = step(env, loop, clock, 22)
    assert is_post(third) and third.get("clip") == clip
    assert len(stub.calls) == 3


def test_the_attempt_limit_is_per_account_another_account_may_still_try_the_clip(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails())
    for minutes in (0, 11, 22):
        step(env, loop, clock, minutes)
    other = step(env, loop, clock, 23, account="ig2")
    assert is_post(other), f"ig2 never tried this clip: {other}"
    assert stub.calls[-1]["account"] == "ig2"


# ================================================================================================================
# 4. two ready clips
# ================================================================================================================
def test_two_ready_clips_first_fails_safe_after_the_wait_either_may_be_taken_and_neither_is_lost(env, loop, clock, monkeypatch, tmp_path):
    a, b = make_clips(env, tmp_path, 2)
    stub = install(monkeypatch, fails())
    first = step(env, loop, clock, 0)
    assert first["clip"] in (a, b)
    wait = step(env, loop, clock, 4)
    assert wait["action"] == "skip" and WAIT in reason(wait)
    second = step(env, loop, clock, 11)
    assert is_post(second) and second["clip"] in (a, b), second
    third = step(env, loop, clock, 22)
    assert is_post(third) and third["clip"] in (a, b), third
    attempted = {c["path"] for c in stub.calls}
    assert attempted <= {path_of(env, a), path_of(env, b)}
    assert {r["status"] for r in rows(env, "SELECT status FROM clips WHERE id IN (?, ?)", a, b)} == {"ready"}, \
        "a safe failure must never change the clip's own status"


def test_two_ready_clips_both_failed_safe_once_both_are_eligible_again_after_the_wait(env, loop, clock, monkeypatch, tmp_path):
    a, b = make_clips(env, tmp_path, 2)
    seed_row(env, a, "failed_safe", minutes_ago=300)
    seed_row(env, b, "failed_safe", minutes_ago=299)
    stub = install(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    res = step(env, loop, clock, 0, dry_run=True)
    assert is_post(res) and res["clip"] in (a, b), res
    assert stub.calls == []


# ================================================================================================================
# 5. "profile busy" keeps its behaviour: no strike, no wait
# ================================================================================================================
def test_a_profile_busy_failure_causes_no_ten_minute_wait(env, loop, clock, monkeypatch, tmp_path):
    (clip,) = make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails(BUSY), fails(BUSY), post_result("published"))
    install_submit(monkeypatch)
    first = step(env, loop, clock, 0)
    assert first["action"] == "post" and first["status"] == "failed_safe"
    assert kv(env, "retry_after:ig1") is None, "profile busy must not set a retry wait"
    second = step(env, loop, clock, 1)
    assert is_post(second) and second.get("clip") == clip, f"profile busy must not make the account wait: {second}"
    third = step(env, loop, clock, 2)
    assert is_post(third), third
    assert len(stub.calls) == 3


def test_a_profile_busy_failure_is_not_a_strike_toward_the_three_hour_cooldown(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 4)  # several clips: the per clip attempt limit is not what is tested
    stub = install(monkeypatch, fails(BUSY), fails(BUSY), fails(BUSY), fails(BUSY))
    for minutes in (0, 1, 2, 3):
        res = step(env, loop, clock, minutes)
        assert res["action"] == "post", (minutes, res)
    assert len(stub.calls) == 4
    assert kv(env, "consec_fail:ig1") in (None, "0")


# ================================================================================================================
# 6. the same clip on another platform or account
# ================================================================================================================
def test_a_failed_safe_on_instagram_does_not_block_or_delay_the_same_clip_on_youtube(env, loop, clock, monkeypatch, tmp_path):
    # no target platform: with one set, routing sends the clip only to that platform's accounts while one is active
    (clip,) = make_clips(env, tmp_path, 1, platform="")
    stub = install(monkeypatch, fails(), post_result("published"))
    install_submit(monkeypatch)
    ig = step(env, loop, clock, 0)
    assert ig["action"] == "post" and ig["status"] == "failed_safe"
    yt = step(env, loop, clock, 1, account="yt1")
    assert is_post(yt) and yt.get("clip") == clip, f"youtube must not wait for instagram's retry timer: {yt}"
    assert WAIT not in reason(yt)
    assert [c["platform"] for c in stub.calls] == ["instagram", "youtube"]


def test_the_ten_minute_wait_belongs_to_the_account_another_instagram_account_posts_at_once(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 2)
    stub = install(monkeypatch, fails(), post_result("published"))
    install_submit(monkeypatch)
    step(env, loop, clock, 0)
    other = step(env, loop, clock, 1, account="ig2")
    assert is_post(other), f"ig2 has no failure of its own and must not wait: {other}"
    assert stub.calls[-1]["account"] == "ig2"


# ================================================================================================================
# 7. the dry-run CLI
# ================================================================================================================
def cli_lines(env, capsys) -> list[dict]:
    from autoclip import cli

    code = cli.main(["--home", str(env.home), "post", "--account", "ig1", "--dry-run"])
    assert code in (0, None)
    return [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.strip().startswith("{")]


def test_the_dry_run_cli_says_the_waiting_reason_during_the_wait_and_offers_the_clip_after_it(env, loop, clock, monkeypatch,
                                                                                               tmp_path, capsys):
    (clip,) = make_clips(env, tmp_path, 1)
    stub = install(monkeypatch, fails())
    step(env, loop, clock, 0)

    at(clock, 5)
    during = cli_lines(env, capsys)
    assert during and during[0]["action"] == "skip" and WAIT in reason(during[0]), during
    assert "ran out" not in reason(during[0]), "the clip is not used up, it is waiting"

    at(clock, 11)
    after = cli_lines(env, capsys)
    assert after and after[0]["action"] == "would_post" and after[0]["clip"] == clip, after
    assert len(stub.calls) == 1, "a dry run never posts"


def test_the_dry_run_cli_does_not_start_or_extend_the_wait(env, loop, clock, monkeypatch, tmp_path, capsys):
    make_clips(env, tmp_path, 1)
    install(monkeypatch, post_result("published"))
    for minutes in (0, 1, 2):
        at(clock, minutes)
        lines = cli_lines(env, capsys)
        assert lines[0]["action"] == "would_post", lines
    assert kv(env, "retry_after:ig1") is None


def test_the_dry_run_cli_still_says_clips_ran_out_when_the_clip_is_used_up(env, loop, clock, monkeypatch, tmp_path, capsys):
    (clip,) = make_clips(env, tmp_path, 1)
    install(monkeypatch, fails())
    for minutes in (0, 11, 22):
        step(env, loop, clock, minutes)
    at(clock, 22 + 4 * 60)
    lines = cli_lines(env, capsys)
    assert lines[0]["action"] == "skip" and "no eligible clip" in reason(lines[0]), lines


# ================================================================================================================
# 8. the 3 hour cooldown after 3 consecutive failures still applies
# ================================================================================================================
def test_three_consecutive_failures_still_start_the_three_hour_cooldown(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 5)  # plenty of fresh clips: only the cooldown can stop the account
    stub = install(monkeypatch, fails())
    for minutes in (0, 11, 22):
        assert step(env, loop, clock, minutes)["action"] == "post"
    assert kv(env, "cooldown:ig1"), "three consecutive failures must set the 3 hour cooldown"
    for minutes in (35, 60, 22 + 150):  # well past the 10 minute wait, inside 3 hours
        res = step(env, loop, clock, minutes)
        assert res["action"] == "skip" and not is_post(res), (minutes, res)
        assert WAIT not in reason(res), "after 3 failures the cooldown reason applies, not the short wait"
    assert len(stub.calls) == 3, "no attempt inside the 3 hour cooldown"
    after = step(env, loop, clock, 22 + 3 * 60 + 5)
    assert is_post(after), f"after the cooldown the account tries again: {after}"
    assert len(stub.calls) == 4


def test_a_success_between_failures_resets_the_streak_so_no_cooldown_starts(env, loop, clock, monkeypatch, tmp_path):
    make_clips(env, tmp_path, 4)
    install_submit(monkeypatch)
    stub = install(monkeypatch, fails(), fails(), post_result("published"), fails())
    outcomes = [step(env, loop, clock, m)["status"] for m in (0, 11, 22)]
    assert outcomes == ["failed_safe", "failed_safe", "published"]
    assert kv(env, "consec_fail:ig1") in (None, "0")
    assert len(stub.calls) == 3
