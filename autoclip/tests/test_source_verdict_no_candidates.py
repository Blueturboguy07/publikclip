"""SV1 to SV4: "No candidate moments found" is a verdict about the source, not a render fault (spec only).

Written from ROUND-SPEC.md and the call shapes of the existing verdict suites, without reading anything under
autoclip/src.

  SV1  an engine error text containing "no candidate moments found" (any letter case) makes clip._run_pipeline raise
       clip.NoSpeech (a SourceVerdict) with the message kept; the loop sets the source aside (kv nospeech:<sha>),
       records no clip failure and no fault signature, and goes on to the next source. The three old markers keep
       their behaviour; a text with none of the four markers stays a render fault.
  SV2  n sources in a row failing with that text leave the render lane unmuted and record no signature.
  SV3  selfheal.release_verdict_mutes(conn, cfg) releases (status "verified", info event
       "lane unmuted: failure is now a source verdict", returns the sig) every muting signature whose recorded error
       text contains the marker (and still the old "no candidate produced a scoreable transcript" one); other
       signatures are untouched; it never raises; a second call releases nothing more.
  SV4  selfheal.is_verdict (the visible face of the "not a code fault" list) is true for the new marker, and the
       classifier and that list agree on the three old markers too.

Only the publikclip subprocess is faked (the same fake as test_source_verdicts.py); everything else runs for real.
"""
from __future__ import annotations

import sqlite3
import subprocess  # noqa: F401  (the fake publikclip replaces subprocess.Popen)
from datetime import timedelta

import pytest

from loopclock import FakeClock
from loopkit import utcnow  # noqa: F401  (importing it installs the fixed midday clock the loop suites need)
from selfimprovekit import NOW, insert_signature, set_status, sig_row

# the whole fake publikclip world of the source verdict suite (fixtures are re-exported on purpose)
from test_source_verdicts import (  # noqa: F401
    _plenty_of_disk, add_joined, add_sources, drain, env, fail_clip, job_sha, kv, log_records, loop, nospeech_keys,
    now, pk, render_muted, run_pipeline, sh, signatures)

# the two real engine messages (the first has a long dash after "found")
VARIANT_DASH = "No candidate moments found \u2014 the video may be too short or too quiet."
VARIANT_COLON = "No candidate moments found: no usable music moments in the audio."
VARIANTS = [VARIANT_DASH, VARIANT_COLON]

NEW_TEXTS = [
    VARIANT_DASH,
    VARIANT_COLON,
    f"publikclip failed: {VARIANT_DASH}",
    f"publikclip failed: {VARIANT_COLON}",
    VARIANT_DASH.lower(),
    VARIANT_COLON.lower(),
    VARIANT_DASH.upper(),
    VARIANT_COLON.upper(),
    "No Candidate Moments Found \u2014 The Video May Be Too Short Or Too Quiet.",
    "NO CANDIDATE MOMENTS FOUND",
    "no candidate moments found",
    "score step failed: No candidate moments found in 4 windows",
    (
        "Traceback (most recent call last):\n"
        '  File "moments.py", line 42, in find\n'
        f"RuntimeError: {VARIANT_COLON}"
    ),
]

# the three markers that were already source verdicts before this round
OLD_TEXTS = [
    "No speech was found in the audio track of the source",
    "publikclip failed: autoclip: No speech was found in the source video",
    "this video has no audio track. publikclip needs speech to find moments.",
    "publikclip failed: This video has NO AUDIO TRACK.",
    "No candidate produced a scoreable transcript.",
    "publikclip failed: no candidate produced a scoreable transcript",
    "NO CANDIDATE PRODUCED A SCOREABLE TRANSCRIPT.",
]

# the old texts that selfheal.is_verdict also accepts in other letter cases or phrasing (it is case-insensitive for
# these two markers; it does not list the scoreable transcript one)
IS_VERDICT_OLD = [
    "No speech was found in the audio track of the source",
    "NO SPEECH WAS FOUND",
    "publikclip failed: autoclip: no speech was found in the source video",
    "this video has no audio track. publikclip needs speech to find moments.",
    "publikclip failed: This video has NO AUDIO TRACK.",
]

# render faults: no marker anywhere, including near misses of the new one
ORDINARY_ERRORS = [
    "score step failed: OpenAI API returned 500",
    "No candidate found in render output",
    "No candidate moment found",
    "No candidate moments were found",
    "candidate moments found",
    "no moments found",
    "No candidate moments",
    "transcript parser crashed with KeyError: 'segments'",
    "ffmpeg exited with code 1 while rendering clip 0",
    "unknown profile 'autoclip' (profile rules file is missing)",
]

SKIP_EVENT = "source has no speech, skipped"
UNMUTE_EVENT = "lane unmuted: failure is now a source verdict"
MUTING_STATUSES = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")


def _ids(prefix, items):
    return [f"{prefix}{i}" for i in range(len(items))]


def skip_events(env, sha=None):
    import json

    return [r for r in log_records(env)
            if SKIP_EVENT in str(r.get("msg", "")) and (sha is None or sha in json.dumps(r, default=str))]


def unmute_events(env):
    return [r for r in log_records(env) if r.get("msg") == UNMUTE_EVENT]


def mute_with_capture(env, sh, *, message, lane="render", stage="render", start=NOW):
    """Three real selfheal.capture calls on one lane, so the signature is created and muted the real way."""
    sig = None
    for i in range(3):
        res = sh.capture(env.conn, env.cfg, stage, None, message=message, lane=lane,
                         now=start + timedelta(minutes=3 * i))
        assert res is not None
        sig = res.sig
    assert sig_row(env.conn, sig)["status"] == "muted"
    assert sh.lane_muted(env.conn, lane) == sig
    return sig


def planted(env, sig, text, *, lane="render", status="muted"):
    insert_signature(env.conn, sig, stage="render", lane=lane, status=status, count=3, muted_at=NOW)
    set_status(env.conn, sig, status, error_type="RuntimeError", error_norm=text)


# ==========================================================================================================
# SV1: classification
# ==========================================================================================================
@pytest.mark.parametrize("text", NEW_TEXTS, ids=_ids("new", NEW_TEXTS))
def test_sv1_no_candidate_moments_raises_nospeech_with_message_kept(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert text in str(info.value), f"original message must be kept: {info.value!s}"
    assert isinstance(info.value, clip.SourceVerdict)
    assert isinstance(info.value, RuntimeError)
    assert not isinstance(info.value, clip.NoUsableClip)


@pytest.mark.parametrize("text", OLD_TEXTS, ids=_ids("old", OLD_TEXTS))
def test_sv1_the_three_old_markers_still_raise_nospeech(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert text in str(info.value)
    assert isinstance(info.value, clip.SourceVerdict)
    assert not isinstance(info.value, clip.NoUsableClip)


@pytest.mark.parametrize("text", [
    "no speech was found",
    "NO SPEECH WAS FOUND",
    "publikclip failed: no speech was found in the source video",
    "publikclip failed: No Speech Was Found",
], ids=["lower", "upper", "wrapped_lower", "title"])
def test_sv1b_no_speech_marker_is_case_insensitive(env, pk, tmp_path, sh, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert text in str(info.value)
    assert isinstance(info.value, clip.SourceVerdict)
    assert sh.is_verdict(text) is True


def test_sv1_the_stock_nospeech_fake_still_raises_nospeech(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default="nospeech")
    with pytest.raises(clip.NoSpeech):
        run_pipeline(env, tmp_path)


@pytest.mark.parametrize("text", ORDINARY_ERRORS, ids=_ids("plain", ORDINARY_ERRORS))
def test_sv1_a_text_with_no_marker_stays_a_render_fault(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    assert not isinstance(info.value, (clip.SourceVerdict, clip.NoSpeech, clip.NoUsableClip))


def test_sv1_loop_sets_the_source_aside_and_goes_on_to_the_next_source(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    bad, good = add_sources(env, "cr-a", 2)
    fake = pk({bad: f"error:{VARIANT_DASH}", good: "ok"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"nospeech:{bad}") == "1"
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    evs = skip_events(env, bad)
    assert len(evs) == 1 and evs[0].get("level") == "info"

    nxt = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert nxt is not None and nxt[0] == "clip" and job_sha(nxt) == good
    loop.heavy_job(env.cfg)
    assert fake.calls == [bad, good]
    assert kv(env, f"clipped:{good}") == "2"
    assert signatures(env) == []


@pytest.mark.parametrize("variant", VARIANTS, ids=["dash", "colon"])
def test_sv1_a_verdict_source_is_never_picked_again(env, loop, sh, pk, now, variant):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    fake = pk(default=f"error:{variant}")

    loop.heavy_job(env.cfg)

    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert fake.calls == [sha], "a source with no candidate moments must be tried exactly once"
    assert signatures(env) == []


# ==========================================================================================================
# SV2: n verdicts in a row never mute the lane
# ==========================================================================================================
@pytest.mark.parametrize("n", [1, 2, 3, 4, 6])
def test_sv2_n_sources_in_a_row_leave_the_render_lane_unmuted(env, loop, sh, pk, monkeypatch, n):
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-a", score=90)
    shas = add_sources(env, "cr-a", n)
    add_joined(env, "cr-b", score=80)
    (good,) = add_sources(env, "cr-b", 1)
    behaviours = {sha: f"error:{VARIANTS[i % 2]}" for i, sha in enumerate(shas)}
    behaviours[good] = "ok"
    fake = pk(behaviours)

    for _ in range(n):
        loop.heavy_job(env.cfg)
        clock.advance(timedelta(minutes=3))

    assert fake.calls == shas
    assert nospeech_keys(env) == set(shas)
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    assert len(skip_events(env)) == n

    # the lane is still open for the waiting source of another campaign
    job = loop.pick_heavy_job(env.conn, env.cfg, clock.now())
    assert job is not None and job[0] == "clip" and job_sha(job) == good
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{good}") == "2"
    assert signatures(env) == []


def test_sv2_control_three_ordinary_render_failures_still_mute_the_render_lane(env, loop, sh, pk, monkeypatch):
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


# ==========================================================================================================
# SV3: release_verdict_mutes
# ==========================================================================================================
@pytest.mark.parametrize("variant", VARIANTS, ids=["dash", "colon"])
def test_sv3_a_lane_muted_by_a_leftover_row_of_the_marker_is_released(env, sh, variant):
    # SV2b: a capture of the marker never mutes, so the muted row is planted the way older code left it
    sig = "aaaa0000000a"
    planted(env, sig, f"publikclip failed: {variant}")
    assert sh.lane_muted(env.conn, "render") == sig

    released = sh.release_verdict_mutes(env.conn, env.cfg)

    assert released == [sig]
    assert sig_row(env.conn, sig)["status"] == "verified"
    assert sh.lane_muted(env.conn, "render") is None
    evs = unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig and evs[0].get("lane") == "render"
    assert evs[0].get("level") == "info"


@pytest.mark.parametrize("text", [
    "publikclip failed: NO CANDIDATE MOMENTS FOUND",
    "publikclip failed: no candidate moments found",
    "publikclip failed: No Candidate Moments Found \u2014 The Video May Be Too Short Or Too Quiet.",
], ids=["upper", "lower", "title"])
def test_sv3_marker_match_ignores_letter_case(env, sh, text):
    planted(env, "aaaa00000001", text)
    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000001"]
    assert sig_row(env.conn, "aaaa00000001")["status"] == "verified"
    assert sh.lane_muted(env.conn, "render") is None


@pytest.mark.parametrize("status", MUTING_STATUSES)
def test_sv3_every_muting_status_is_released(env, sh, status):
    planted(env, "aaaa00000002", f"publikclip failed: {VARIANT_COLON}", status=status)
    assert sh.lane_muted(env.conn, "render") == "aaaa00000002"

    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000002"]

    assert sig_row(env.conn, "aaaa00000002")["status"] == "verified"
    assert sh.lane_muted(env.conn, "render") is None
    assert len(unmute_events(env)) == 1


@pytest.mark.parametrize("text", [
    "publikclip failed: No speech was found in the audio track of the source",
    "publikclip failed: NO SPEECH WAS FOUND",
    "publikclip failed: this video has no audio track. publikclip needs speech to find moments.",
    "publikclip failed: This Video Has NO AUDIO TRACK",
], ids=["speech", "speech_upper", "audio", "audio_title"])
def test_sv3b_the_other_two_old_markers_are_released_too(env, sh, text):
    planted(env, "aaaa0000000c", text)
    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa0000000c"]
    assert sig_row(env.conn, "aaaa0000000c")["status"] == "verified"
    assert sh.lane_muted(env.conn, "render") is None


def test_sv3_the_old_scoreable_transcript_marker_is_still_released(env, sh):
    planted(env, "aaaa00000003", "publikclip failed: No candidate produced a scoreable transcript.")
    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000003"]
    assert sig_row(env.conn, "aaaa00000003")["status"] == "verified"
    assert sh.lane_muted(env.conn, "render") is None


def test_sv3_a_signature_without_the_marker_is_not_released(env, sh):
    planted(env, "aaaa00000004", "publikclip failed: render crashed in the hook stage")
    planted(env, "aaaa00000005", "publikclip failed: No candidate moment found", lane="post:instagram")
    before = {s: dict(sig_row(env.conn, s)) for s in ("aaaa00000004", "aaaa00000005")}

    assert sh.release_verdict_mutes(env.conn, env.cfg) == []

    for s, row in before.items():
        assert dict(sig_row(env.conn, s)) == row
    assert sh.lane_muted(env.conn, "render") == "aaaa00000004"
    assert sh.lane_muted(env.conn, "post:instagram") == "aaaa00000005"
    assert unmute_events(env) == []


def test_sv3_only_the_marker_signature_is_released_when_both_kinds_exist(env, sh):
    planted(env, "aaaa00000006", f"publikclip failed: {VARIANT_DASH}")
    planted(env, "aaaa00000007", "publikclip failed: ffmpeg segfault during render")

    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000006"]

    assert sig_row(env.conn, "aaaa00000006")["status"] == "verified"
    assert sig_row(env.conn, "aaaa00000007")["status"] == "muted"
    assert sh.lane_muted(env.conn, "render") == "aaaa00000007"
    evs = unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == "aaaa00000006"


def test_sv3_a_non_muting_signature_with_the_marker_is_untouched(env, sh):
    res = sh.capture(env.conn, env.cfg, "render", None, message=f"publikclip failed: {VARIANT_COLON}",
                     lane="render", now=NOW)
    assert res is not None and res.status == "open"
    before = dict(sig_row(env.conn, res.sig))

    assert sh.release_verdict_mutes(env.conn, env.cfg) == []

    assert dict(sig_row(env.conn, res.sig)) == before
    assert unmute_events(env) == []


def test_sv3_a_second_call_releases_nothing_and_logs_nothing(env, sh):
    planted(env, "aaaa00000008", f"publikclip failed: {VARIANT_DASH}")
    planted(env, "aaaa00000009", f"publikclip failed: {VARIANT_COLON}", lane="post:instagram")

    first = sh.release_verdict_mutes(env.conn, env.cfg)
    assert sorted(first) == ["aaaa00000008", "aaaa00000009"]
    rows = {s: dict(sig_row(env.conn, s)) for s in first}
    events = len(unmute_events(env))
    assert events == 2

    assert sh.release_verdict_mutes(env.conn, env.cfg) == []
    assert sh.release_verdict_mutes(env.conn, env.cfg) == []

    assert {s: dict(sig_row(env.conn, s)) for s in first} == rows
    assert len(unmute_events(env)) == events


def test_sv3_with_nothing_to_release_returns_an_empty_list(env, sh):
    assert sh.release_verdict_mutes(env.conn, env.cfg) == []


def test_sv3_never_raises_on_a_closed_connection(env, sh, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "closed.db"))
    conn.close()
    assert sh.release_verdict_mutes(conn, env.cfg) == []


def test_sv3_never_raises_when_the_connection_itself_fails(env, sh):
    class Broken:
        def __getattr__(self, name):
            raise sqlite3.OperationalError("database is locked")

    assert sh.release_verdict_mutes(Broken(), env.cfg) == []


def test_sv3_a_release_frees_the_render_lane_for_the_waiting_source(env, loop, sh, pk, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    add_joined(env, "cr-wait", score=90)
    (sha,) = add_sources(env, "cr-wait", 1)
    sig = "aaaa0000000b"
    planted(env, sig, f"publikclip failed: {VARIANT_DASH}")
    assert sh.lane_muted(env.conn, "render") == sig
    assert loop.pick_heavy_job(env.conn, env.cfg, clock.now()) is None

    assert sh.release_verdict_mutes(env.conn, env.cfg) == [sig]

    pk(default="ok")
    job = loop.pick_heavy_job(env.conn, env.cfg, clock.now())
    assert job is not None and job[0] == "clip" and job_sha(job) == sha
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{sha}") == "2"


# ==========================================================================================================
# SV4: one list in both places (checked through selfheal.is_verdict, the visible face of selfheal's list)
# ==========================================================================================================
@pytest.mark.parametrize("text", NEW_TEXTS, ids=_ids("new", NEW_TEXTS))
def test_sv4_is_verdict_is_true_for_the_new_marker(sh, text):
    assert sh.is_verdict(text) is True, text


@pytest.mark.parametrize("text", IS_VERDICT_OLD, ids=_ids("old", IS_VERDICT_OLD))
def test_sv4_is_verdict_is_still_true_for_the_old_markers(sh, text):
    assert sh.is_verdict(text) is True, text


@pytest.mark.parametrize("text", ORDINARY_ERRORS, ids=_ids("plain", ORDINARY_ERRORS))
def test_sv4_is_verdict_is_false_for_a_text_with_no_marker(sh, text):
    assert sh.is_verdict(text) is False, text


AGREE = [*NEW_TEXTS, *OLD_TEXTS[:4], *ORDINARY_ERRORS]


@pytest.mark.parametrize("text", AGREE, ids=_ids("t", AGREE))
def test_sv4_classifier_and_selfheal_list_agree_on_nospeech(env, pk, tmp_path, sh, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    assert isinstance(info.value, clip.NoSpeech) == sh.is_verdict(text)
