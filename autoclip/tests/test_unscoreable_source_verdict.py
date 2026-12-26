"""Unscoreable footage is a source verdict, and a lane muted for it is released at loop start.

Written strictly from ROUND-SPEC.md (sections 1 and 2) and existing test helpers, without reading
anything under autoclip/src.

Covers:
  1. Engine failure containing "No candidate produced a scoreable transcript" (case-insensitive):
     - clip._run_pipeline raises clip.NoSpeech (a SourceVerdict and RuntimeError) with the message kept;
     - loop records kv nospeech:<sha> = "1", logs info event "source has no speech, skipped", never picks
       the source again, records no clip failure, reports nothing to self-heal, and clips the campaign's
       other sources right after;
     - three (or more) unscoreable sources never mute the render lane;
     - the once-per-campaign owner notice for "every source has no speech" applies;
     - ordinary and near-miss errors still behave as render faults and mute after 3 identical failures.
  2. At loop start (first tick after process start):
     - every self-heal signature currently muting a lane whose recorded error text contains
       "no candidate produced a scoreable transcript" (case-insensitive) stops muting: its status moves
       to an existing resolved/unmuted status ("open" or "verified"), selfheal.lane_muted returns None
       for that lane (unless another signature mutes it), and one info event
       "lane unmuted: failure is now a source verdict" is logged with sig and lane;
     - signatures with any other error text stay untouched;
     - running loop start again changes nothing and logs nothing.
"""
from __future__ import annotations

import json
import subprocess  # noqa: F401  (the fake publikclip replaces subprocess.Popen)
from datetime import timedelta

import pytest

from loopclock import FakeClock
from loopkit import _patch_everywhere, neutralize_stages, utcnow  # noqa: F401
from selfimprovekit import NOW, insert_signature, set_status, sig_row

# Reuse the fake publikclip and loop harness from test_source_verdicts.py (re-exported fixtures are intentional)
from test_source_verdicts import (  # noqa: F401
    _plenty_of_disk, add_joined, add_sources, drain, env, fail_clip, job_cid, job_sha, kv, kv_set,
    log_records, loop, nospeech_keys, now, pk, render_muted, run_pipeline, sh, signatures, use_settings,
)

LIVE_TEXT = "No candidate produced a scoreable transcript."
LIVE_WRAPPED = f"publikclip failed: {LIVE_TEXT}"
SKIP_EVENT = "source has no speech, skipped"
UNMUTE_EVENT = "lane unmuted: failure is now a source verdict"

MUTING_STATUSES = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")
RESOLVED_STATUSES = ("open", "verified")

UNSCOREABLE_TEXTS = [
    LIVE_TEXT,
    "No candidate produced a scoreable transcript",
    LIVE_WRAPPED,
    "no candidate produced a scoreable transcript.",
    "NO CANDIDATE PRODUCED A SCOREABLE TRANSCRIPT.",
    "No Candidate Produced A Scoreable Transcript",
    "score step failed: No candidate produced a scoreable transcript in 4 windows",
    (
        'Traceback (most recent call last):\n'
        '  File "score.py", line 42, in score\n'
        'RuntimeError: No candidate produced a scoreable transcript.'
    ),
]

ORDINARY_ERRORS = [
    "score step failed: OpenAI API returned 500",
    "No candidate found in render output",
    "transcript parser crashed with KeyError: 'segments'",
    "ffmpeg exited with code 1 while rendering clip 0",
    "unknown profile 'autoclip' (profile rules file is missing)",
]


# ----------------------------------------------------------------------------------------------------------
# Local helpers
# ----------------------------------------------------------------------------------------------------------
def skip_info_events(env, sha: str | None = None) -> list[dict]:
    out = []
    for r in log_records(env):
        if SKIP_EVENT in str(r.get("msg", "")) and (sha is None or sha in json.dumps(r, default=str)):
            out.append(r)
    return out


def unmute_events(env) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNMUTE_EVENT]


def speech_notes(env) -> int:
    logged = sum(
        1
        for r in log_records(env)
        if r.get("notify_owner") and "no speech" in str(r.get("msg", "")).lower()
    )
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [
        ln
        for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
        if "no speech" in ln.lower()
    ]
    return max(logged, len(lines))


def mute_lane_with_capture(
    env,
    sh,
    *,
    message: str,
    lane: str = "render",
    stage: str = "render",
    start=NOW,
) -> str:
    """Drive 3 real selfheal.capture calls on `lane` so the signature is created and muted authentically."""
    sig = None
    for i in range(3):
        res = sh.capture(
            env.conn,
            env.cfg,
            stage,
            None,
            message=message,
            lane=lane,
            now=start + timedelta(minutes=3 * i),
        )
        assert res is not None
        sig = res.sig
    assert sig is not None
    assert sig_row(env.conn, sig)["status"] == "muted"
    assert sh.lane_muted(env.conn, lane) is not None
    return sig


def prepare_loop_run(monkeypatch, *, stub_heavy: bool = True) -> None:
    """Neutralize external stages and git update checks so loop.run runs cleanly offline."""
    from autoclip import loop as loopmod
    from autoclip import post as postmod
    from autoclip import selfupdate
    from autoclip import submit as submitmod

    neutralize_stages(monkeypatch)
    _patch_everywhere(monkeypatch, selfupdate.check_for_update, lambda *a, **k: [])
    monkeypatch.setattr(selfupdate, "check_for_update", lambda *a, **k: [])
    if hasattr(selfupdate, "record_start_heads"):
        _patch_everywhere(monkeypatch, selfupdate.record_start_heads, lambda *a, **k: None)
        monkeypatch.setattr(selfupdate, "record_start_heads", lambda *a, **k: None)
    if hasattr(postmod, "recheck_unknown"):
        _patch_everywhere(monkeypatch, postmod.recheck_unknown, lambda *a, **k: None)
    if hasattr(submitmod, "submit"):
        _patch_everywhere(monkeypatch, submitmod.submit, lambda *a, **k: None)
    if stub_heavy:
        noop = lambda *a, **k: "noop"
        _patch_everywhere(monkeypatch, loopmod.heavy_job, noop)
        monkeypatch.setattr(loopmod, "heavy_job", noop)


def start_loop(env, loop, monkeypatch, *, max_ticks: int = 1, stub_heavy: bool = True) -> int:
    prepare_loop_run(monkeypatch, stub_heavy=stub_heavy)
    code = loop.run(env.cfg, max_ticks=max_ticks, sleep=lambda _s: None)
    assert code == 0, f"expected clean loop exit 0, got {code}"
    return code


# ==========================================================================================================
# Section 1: Unscoreable footage is a source verdict
# ==========================================================================================================
@pytest.mark.parametrize("text", UNSCOREABLE_TEXTS, ids=[f"unscoreable_{i}" for i in range(len(UNSCOREABLE_TEXTS))])
def test_unscoreable_engine_failure_raises_nospeech_with_message_kept(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert text in str(info.value), f"original message must be kept: {info.value!s}"
    assert isinstance(info.value, clip.SourceVerdict)
    assert isinstance(info.value, RuntimeError)
    assert not isinstance(info.value, clip.NoUsableClip)


@pytest.mark.parametrize("text", ORDINARY_ERRORS, ids=[f"ordinary_{i}" for i in range(len(ORDINARY_ERRORS))])
def test_control_ordinary_and_near_miss_errors_stay_plain_runtime_error(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    assert not isinstance(info.value, (clip.SourceVerdict, clip.NoSpeech, clip.NoUsableClip))


def test_control_existing_nospeech_text_still_raises_nospeech(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default="nospeech")
    with pytest.raises(clip.NoSpeech):
        run_pipeline(env, tmp_path)


def test_unscoreable_source_sets_nospeech_logs_info_skips_selfheal_and_is_never_picked_again(
    env, loop, sh, pk, now
):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    fake = pk(default=f"error:{LIVE_TEXT}")

    loop.heavy_job(env.cfg)

    assert kv(env, f"nospeech:{sha}") == "1"
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None

    evs = skip_info_events(env, sha)
    assert len(evs) == 1, f"expected one '{SKIP_EVENT}' event for {sha}, got {evs}"
    assert evs[0].get("level") == "info"

    # Never picked again on subsequent ticks or heavy_job passes
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert fake.calls == [sha], "an unscoreable source must be tried exactly once"
    assert signatures(env) == []


def test_second_source_of_same_campaign_is_clipped_right_after_unscoreable_source(
    env, loop, sh, pk, now
):
    add_joined(env, "cr-same")
    bad, good = add_sources(env, "cr-same", 2)
    fake = pk({bad: f"error:{LIVE_TEXT}", good: "ok"})

    # First pass hits the unscoreable source
    loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{bad}") == "1"
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None

    # Picker immediately moves on to the second source of the same campaign
    next_job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert next_job is not None and next_job[0] == "clip" and job_sha(next_job) == good

    # Second pass clips it cleanly
    loop.heavy_job(env.cfg)
    assert fake.calls == [bad, good]
    assert kv(env, f"clipped:{good}") == "2"
    assert len(env.rows("SELECT id FROM clips WHERE campaign_id='cr-same'")) == 2
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    assert speech_notes(env) == 0


def test_three_unscoreable_sources_never_mute_the_render_lane(env, loop, sh, pk, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-a", score=90)
    s0, s1, s2 = add_sources(env, "cr-a", 3)
    add_joined(env, "cr-b", score=80)
    (good,) = add_sources(env, "cr-b", 1)

    fake = pk({
        s0: f"error:{LIVE_TEXT}",
        s1: f"error:{LIVE_TEXT.lower()}",
        s2: f"error:{LIVE_TEXT.upper()}",
        good: "ok",
    })

    for _ in range(3):
        loop.heavy_job(env.cfg)
        clock.advance(timedelta(minutes=3))

    assert fake.calls == [s0, s1, s2]
    assert nospeech_keys(env) == {s0, s1, s2}
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    assert len(skip_info_events(env)) == 3

    # The render lane is still open for waiting sources of other campaigns
    job = loop.pick_heavy_job(env.conn, env.cfg, clock.now())
    assert job is not None and job[0] == "clip" and job_cid(job) == "cr-b" and job_sha(job) == good
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{good}") == "2"
    assert signatures(env) == []


def test_control_three_ordinary_render_failures_still_mute_the_render_lane(env, loop, sh, pk, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-a", score=90)
    (bad,) = add_sources(env, "cr-a", 1)
    add_joined(env, "cr-b", score=80)
    add_sources(env, "cr-b", 1)
    pk(default="error:score step failed: OpenAI API returned 500")

    for _ in range(3):
        loop.heavy_job(env.cfg)
        clock.advance(timedelta(minutes=3))

    assert nospeech_keys(env) == set()
    assert fail_clip(env).get(f"fail:clip:{bad}") == "3"
    (row,) = signatures(env)
    assert row["lane"] == "render" and row["status"] == "muted" and row["count"] == 3
    assert render_muted(env, sh) == row["sig"]
    assert loop.pick_heavy_job(env.conn, env.cfg, clock.now()) is None


def test_owner_notice_sent_once_when_every_source_is_unscoreable(env, loop, sh, pk, now):
    add_joined(env, "cr-silent")
    shas = add_sources(env, "cr-silent", 2)
    pk(default=f"error:{LIVE_TEXT}")

    drain(env, loop, now)
    for _ in range(3):
        loop.heavy_job(env.cfg)

    assert nospeech_keys(env) == set(shas)
    assert speech_notes(env) == 1, "owner must be notified exactly once when every source is unscoreable"
    assert loop.pending_joined(env.conn) == []
    assert signatures(env) == []


def test_owner_notice_sent_once_for_mix_of_nospeech_and_unscoreable_sources(env, loop, sh, pk, now):
    add_joined(env, "cr-mix")
    s0, s1 = add_sources(env, "cr-mix", 2)
    pk({s0: "nospeech", s1: f"error:{LIVE_TEXT}"})

    drain(env, loop, now)

    assert nospeech_keys(env) == {s0, s1}
    assert speech_notes(env) == 1
    assert signatures(env) == []


def test_live_incident_single_unscoreable_source_does_not_block_waiting_sources(
    env, loop, sh, pk, monkeypatch, tmp_path
):
    """Live facts (2026-12-15): one unscoreable source ('1212 _1__1_.mp4') must not repeat 3x or mute waiting sources."""
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-incident", score=95)
    p = tmp_path / "1212 _1__1_.mp4"
    p.write_bytes(b"\x00" * 64)
    bad_sha = "cr-incident-1212"
    env.conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (bad_sha, "cr-incident", str(p), "2026-12-01T00:00:00+00:00"),
    )
    env.conn.commit()

    add_joined(env, "cr-wait1", score=80)
    (w1,) = add_sources(env, "cr-wait1", 1)
    add_joined(env, "cr-wait2", score=70)
    (w2,) = add_sources(env, "cr-wait2", 1)

    bad_stem = p.stem
    fake = pk({bad_stem: f"error:{LIVE_TEXT}", w1: "ok", w2: "ok"})

    for _ in range(3):
        loop.heavy_job(env.cfg)
        clock.advance(timedelta(minutes=3))

    assert fake.calls.count(bad_stem) == 1, f"expected 1 attempt on bad source, got {fake.calls}"
    assert kv(env, f"nospeech:{bad_sha}") == "1"
    assert kv(env, f"clipped:{w1}") == "2"
    assert kv(env, f"clipped:{w2}") == "2"
    assert render_muted(env, sh) is None
    assert signatures(env) == []


# ==========================================================================================================
# Section 2: A lane muted for that failure is released at loop start
# ==========================================================================================================
def test_lane_muted_by_unscoreable_text_is_released_at_loop_start(env, loop, sh, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    sig = mute_lane_with_capture(env, sh, message=LIVE_WRAPPED, lane="render", stage="render", start=NOW)

    start_loop(env, loop, monkeypatch, max_ticks=1)

    assert sh.lane_muted(env.conn, "render") is None
    row = sig_row(env.conn, sig)
    assert row["status"] not in MUTING_STATUSES
    assert row["status"] in RESOLVED_STATUSES, f"expected an existing resolved/unmuted status, got {row['status']!r}"

    evs = unmute_events(env)
    assert len(evs) == 1, f"expected one '{UNMUTE_EVENT}' event, got {evs}"
    assert evs[0].get("level") == "info"
    assert evs[0].get("sig") == sig
    assert evs[0].get("lane") == "render"


def test_release_at_loop_start_matches_error_text_case_insensitively(env, loop, sh, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    sig = "be999a6c6cab"
    insert_signature(
        env.conn,
        sig,
        stage="render",
        lane="render",
        status="muted",
        count=3,
        muted_at=NOW,
    )
    set_status(
        env.conn,
        sig,
        "muted",
        error_type="RuntimeError",
        error_norm="publikclip failed: NO CANDIDATE PRODUCED A SCOREABLE TRANSCRIPT.",
    )
    assert sh.lane_muted(env.conn, "render") == sig

    start_loop(env, loop, monkeypatch, max_ticks=1)

    assert sh.lane_muted(env.conn, "render") is None
    assert sig_row(env.conn, sig)["status"] in RESOLVED_STATUSES
    evs = unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig and evs[0].get("lane") == "render"
    assert evs[0].get("level") == "info"


@pytest.mark.parametrize("muting_status", MUTING_STATUSES)
def test_release_at_loop_start_releases_every_muting_status(env, loop, sh, monkeypatch, muting_status):
    FakeClock(NOW).install(monkeypatch)
    sig = mute_lane_with_capture(env, sh, message=LIVE_WRAPPED, lane="render", stage="render", start=NOW)
    set_status(env.conn, sig, muting_status, count=3, muted_at=NOW.isoformat())
    assert sh.lane_muted(env.conn, "render") == sig

    start_loop(env, loop, monkeypatch, max_ticks=1)

    assert sh.lane_muted(env.conn, "render") is None
    assert sig_row(env.conn, sig)["status"] in RESOLVED_STATUSES
    evs = unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig and evs[0].get("lane") == "render"


def test_lane_muted_by_a_different_error_stays_muted_at_loop_start(env, loop, sh, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    render_sig = mute_lane_with_capture(
        env, sh, message="publikclip failed: render crashed in the hook stage", lane="render", stage="render", start=NOW
    )
    post_sig = mute_lane_with_capture(
        env,
        sh,
        message="could not find the Share button on the Instagram composer",
        lane="post:instagram",
        stage="post",
        start=NOW,
    )

    start_loop(env, loop, monkeypatch, max_ticks=1)

    assert sh.lane_muted(env.conn, "render") == render_sig
    assert sig_row(env.conn, render_sig)["status"] == "muted"
    assert sh.lane_muted(env.conn, "post:instagram") == post_sig
    assert sig_row(env.conn, post_sig)["status"] == "muted"
    assert unmute_events(env) == []


def test_lane_with_unscoreable_and_other_muting_signature_stays_muted_by_the_other(env, loop, sh, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    sig_verdict = mute_lane_with_capture(env, sh, message=LIVE_WRAPPED, lane="render", stage="render", start=NOW)
    sig_other = mute_lane_with_capture(
        env,
        sh,
        message="publikclip failed: ffmpeg segfault during render",
        lane="render",
        stage="render",
        start=NOW + timedelta(minutes=15),
    )

    start_loop(env, loop, monkeypatch, max_ticks=1)

    assert sig_row(env.conn, sig_verdict)["status"] in RESOLVED_STATUSES
    assert sig_row(env.conn, sig_other)["status"] == "muted"
    assert sh.lane_muted(env.conn, "render") == sig_other
    evs = unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig_verdict and evs[0].get("lane") == "render"


def test_release_at_loop_start_is_idempotent_across_ticks_and_restarts(env, loop, sh, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    sig = mute_lane_with_capture(env, sh, message=LIVE_WRAPPED, lane="render", stage="render", start=NOW)

    # First start releases and logs once
    start_loop(env, loop, monkeypatch, max_ticks=1)
    first_row = dict(sig_row(env.conn, sig))
    assert first_row["status"] in RESOLVED_STATUSES
    assert len(unmute_events(env)) == 1

    # Restarting the loop and running multiple ticks changes nothing and logs nothing
    clock.advance(timedelta(minutes=5))
    start_loop(env, loop, monkeypatch, max_ticks=1)
    clock.advance(timedelta(minutes=5))
    start_loop(env, loop, monkeypatch, max_ticks=3)

    assert dict(sig_row(env.conn, sig)) == first_row
    assert sh.lane_muted(env.conn, "render") is None
    assert len(unmute_events(env)) == 1, "subsequent loop starts must not re-log the unmute event"


def test_non_muting_unscoreable_signature_is_untouched_and_logs_nothing(env, loop, sh, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    res = sh.capture(env.conn, env.cfg, "render", None, message=LIVE_WRAPPED, lane="render", now=NOW)
    assert res is not None and res.status == "open" and res.count == 1

    start_loop(env, loop, monkeypatch, max_ticks=1)

    row = sig_row(env.conn, res.sig)
    assert row["status"] == "open" and row["count"] == 1
    assert unmute_events(env) == []


def test_after_loop_start_releases_render_lane_waiting_source_is_picked_and_clipped(
    env, loop, sh, pk, monkeypatch
):
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-wait", score=90)
    (sha,) = add_sources(env, "cr-wait", 1)
    sig = mute_lane_with_capture(env, sh, message=LIVE_WRAPPED, lane="render", stage="render", start=NOW)

    # Before loop start, the muted render lane blocks the waiting source
    assert loop.pick_heavy_job(env.conn, env.cfg, clock.now()) is None

    # Starting the loop releases the mute
    with monkeypatch.context() as mp:
        start_loop(env, loop, mp, max_ticks=1, stub_heavy=True)

    assert sh.lane_muted(env.conn, "render") is None
    assert len(unmute_events(env)) == 1 and unmute_events(env)[0].get("sig") == sig

    # Immediately after loop start, the waiting source is picked and clipped
    pk(default="ok")
    job = loop.pick_heavy_job(env.conn, env.cfg, clock.now())
    assert job is not None and job[0] == "clip" and job_cid(job) == "cr-wait" and job_sha(job) == sha
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{sha}") == "2"
