"""Footage with no audio track is a verdict about the footage, not a render fault (spec only).

Spec: spec-noaudio.md. Live: publikclip failed on a silent source with "publikclip failed: this video has no audio
track. publikclip needs speech to find moments." The bot retried it, counted render faults, and after three the whole
render lane was muted. The spec:

  1. a publikclip failure whose error text says "no audio track" (any letter case) raises clip.NoSpeech with the
     original message kept;
  2. so the source gets its no-speech verdict stored (kv nospeech:<sha>), the event "source has no speech, skipped" is
     logged, the "every source has no speech" owner notice logic applies, no clip failure is counted, self-heal never
     sees it, the render lane is never muted however many such sources come in a row, and the next heavy job moves
     on to another source;
  3. selfheal.is_verdict is true for a text containing "no audio track";
  4. every other failure text behaves as before (a render fault that counts toward muting).

Same harness as test_source_verdicts.py: only the publikclip subprocess is faked (subprocess.Popen, so the real
clip._run_pipeline classifies the error text); pick_heavy_job, heavy_job, self-heal and the database run for real.

Assumptions (also listed in the report):
  * selfheal.is_verdict takes the error text as its one argument and returns a bool;
  * the "source has no speech, skipped" event is a log record whose msg contains that sentence;
  * the stored verdict is the same value a no-speech source gets today (kv nospeech:<sha> == "1").
"""
from __future__ import annotations

import json
import subprocess  # noqa: F401  (the fake publikclip replaces subprocess.Popen)

import pytest

from loopkit import utcnow  # noqa: F401  (importing it installs the fixed midday clock the loop suites need)

# the whole fake publikclip world of the source verdict suite (fixtures are re-exported on purpose)
from test_source_verdicts import (  # noqa: F401
    _plenty_of_disk, add_joined, add_sources, drain, env, fail_clip, job_sha, kv, kv_set, log_records, loop, now, pk,
    render_muted, run_pipeline, sh, signatures)

LIVE = "this video has no audio track. publikclip needs speech to find moments."
NOAUDIO = f"error:{LIVE}"
SPEECHLESS = "nospeech"
EVENT = "source has no speech, skipped"
THRESHOLD_PLUS = 7  # more sources than the mute threshold (3) and then some

# every text that must be read as "no audio track"
NO_AUDIO_TEXTS = [
    LIVE,
    "publikclip failed: " + LIVE,
    "THIS VIDEO HAS NO AUDIO TRACK. PUBLIKCLIP NEEDS SPEECH TO FIND MOMENTS.",
    "This Video Has No Audio Track",
    "no audio track",
    "No audio track",
    "ffprobe: input.mp4: no audio track found, nothing to transcribe",
    "autoclip: source rejected (no audio track) before transcription",
    "Traceback (most recent call last):\n  File \"probe.py\", line 12, in probe\nRuntimeError: no audio track in container",
]
# texts that look close but must keep behaving as a render fault
NEIGHBOURS = [
    "audio track missing codec",
    "no video track",
    "the audio track could not be decoded",
    "ffmpeg exited with code 1 while rendering clip 0",
    "Traceback (most recent call last):\n  File \"render.py\", line 88, in render\nKeyError: 'segments'",
    "unknown profile 'autoclip' (profile rules file is missing)",
]


def noaudio_keys(env) -> set[str]:
    return {r[0].split(":", 1)[1] for r in env.rows("SELECT key FROM kv WHERE key LIKE 'nospeech:%'")}


def event_count(env, sha: str | None = None) -> int:
    n = 0
    for r in log_records(env):
        if EVENT in str(r.get("msg", "")) and (sha is None or sha in json.dumps(r, default=str)):
            n += 1
    return n


def speech_notes(env) -> int:
    """How many times the owner was told that no source of a campaign has speech: the larger of the notify_owner
    log events and the needs-you lines that mention it (the way test_join_gate_nospeech counts them)."""
    logged = sum(1 for r in log_records(env) if r.get("notify_owner") and "no speech" in str(r.get("msg", "")).lower())
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [ln for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
             if "no speech" in ln.lower()]
    return max(logged, len(lines))


# ================================================================================================================
# 1. the clip step classifies the error text
# ================================================================================================================
@pytest.mark.parametrize("text", NO_AUDIO_TEXTS, ids=[f"text{i}" for i in range(len(NO_AUDIO_TEXTS))])
def test_a_no_audio_track_failure_raises_no_speech_with_the_message_kept(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert text in str(info.value), f"the original message is kept: {info.value!s}"
    assert isinstance(info.value, clip.SourceVerdict) and isinstance(info.value, RuntimeError)
    assert not isinstance(info.value, clip.NoUsableClip)


def test_the_live_message_is_raised_with_the_wording_of_the_live_failure(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default=NOAUDIO)
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert "this video has no audio track. publikclip needs speech to find moments." in str(info.value)
    assert str(info.value).startswith("publikclip failed")


def test_control_the_old_no_speech_text_is_still_no_speech(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default=SPEECHLESS)
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert "No speech was found" in str(info.value)


@pytest.mark.parametrize("text", NEIGHBOURS, ids=[f"neighbour{i}" for i in range(len(NEIGHBOURS))])
def test_a_near_miss_text_stays_a_plain_runtime_error(env, pk, tmp_path, text):
    import autoclip.clip as clip

    pk(default=f"error:{text}")
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    verdicts = tuple(getattr(clip, n) for n in ("SourceVerdict", "NoSpeech", "NoUsableClip") if hasattr(clip, n))
    assert not isinstance(info.value, verdicts), f"not a verdict about the footage: {info.value!s}"
    assert str(info.value).startswith("publikclip failed")


def test_a_failure_without_any_result_text_stays_a_plain_runtime_error(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default="fault")
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    assert not isinstance(info.value, clip.SourceVerdict)


# ================================================================================================================
# 2. what the real heavy job does with a no-audio source
# ================================================================================================================
def test_a_no_audio_source_gets_the_stored_verdict_the_event_and_no_failure(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    fake = pk({sha: NOAUDIO})
    loop.heavy_job(env.cfg)
    assert fake.calls == [sha]
    assert kv(env, f"nospeech:{sha}") == "1", "the no-speech verdict is stored for the source"
    assert fail_clip(env) == {}, "no clip failure is counted"
    assert int(kv(env, f"fail:clip:{sha}") or 0) == 0
    assert signatures(env) == [], "self-heal captured nothing"
    assert render_muted(env, sh) is None
    assert event_count(env, sha) == 1, [r for r in log_records(env) if "speech" in json.dumps(r)]


def test_control_a_no_speech_source_gets_exactly_the_same_outcome(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    pk({sha: SPEECHLESS})
    loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{sha}") == "1" and fail_clip(env) == {} and signatures(env) == []
    assert event_count(env, sha) == 1, "control: the event exists today for a no-speech source"


def test_a_source_with_audio_gets_no_verdict_and_no_event(env, loop, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    pk({sha: "ok"})
    loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{sha}") is None and event_count(env) == 0
    assert kv(env, f"clipped:{sha}") == "2", "control: the fake world clips a source with audio"


def test_the_no_audio_verdict_is_final_publikclip_runs_once(env, loop, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    fake = pk({sha: NOAUDIO})
    loop.heavy_job(env.cfg)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "the source is not picked again"
    drain(env, loop, now)
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert fake.calls == [sha], "never tried again"
    assert event_count(env, sha) == 1


def test_the_next_heavy_job_works_another_source(env, loop, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    fake = pk(default=NOAUDIO)
    first = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert first[0] == "clip"
    loop.heavy_job(env.cfg)
    second = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert second is not None and second[0] == "clip", second
    assert job_sha(second) != job_sha(first) and job_sha(second) in shas
    loop.heavy_job(env.cfg)
    third = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert third is not None and job_sha(third) not in {job_sha(first), job_sha(second)}
    loop.heavy_job(env.cfg)
    assert sorted(fake.calls) == sorted(shas), "each source is tried exactly once"
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None


def test_after_no_audio_sources_the_good_source_and_the_next_campaign_are_clipped(env, loop, sh, pk, now):
    add_joined(env, "cr-a", score=90.0)
    add_joined(env, "cr-b", score=40.0)
    a = add_sources(env, "cr-a", 3)
    (b,) = add_sources(env, "cr-b", 1)
    fake = pk({a[0]: NOAUDIO, a[1]: NOAUDIO, a[2]: "ok", b: "ok"})
    drain(env, loop, now)
    assert sorted(fake.calls) == sorted([*a, b])
    assert noaudio_keys(env) == {a[0], a[1]}
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert kv(env, f"clipped:{a[2]}") == "2" and kv(env, f"clipped:{b}") == "2"
    assert len(env.rows("SELECT id FROM clips WHERE campaign_id='cr-b'")) == 2, "the next campaign got its clips"


def test_the_owner_is_told_once_when_every_source_is_without_audio(env, loop, pk, now):
    add_joined(env, "cr-a", title="Silent Podcast")
    add_sources(env, "cr-a", 3)
    pk(default=NOAUDIO)
    drain(env, loop, now)
    assert speech_notes(env) == 1
    for _ in range(4):
        loop.heavy_job(env.cfg)
    assert speech_notes(env) == 1, "later passes do not repeat it"
    assert loop.pending_joined(env.conn) == [], "an exhausted campaign does not hold the join gate"


def test_control_the_owner_notice_is_the_same_for_no_speech_sources(env, loop, pk, now):
    add_joined(env, "cr-a", title="Silent Podcast")
    add_sources(env, "cr-a", 3)
    pk(default=SPEECHLESS)
    drain(env, loop, now)
    assert speech_notes(env) == 1 and loop.pending_joined(env.conn) == []


def test_the_owner_is_not_told_while_a_source_still_has_audio(env, loop, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk({shas[0]: NOAUDIO, shas[1]: NOAUDIO, shas[2]: "ok"})
    drain(env, loop, now)
    assert speech_notes(env) == 0


# ================================================================================================================
# the render lane is never muted, with a control
# ================================================================================================================
def test_many_no_audio_sources_in_a_row_never_mute_the_render_lane(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", THRESHOLD_PLUS)
    fake = pk(default=NOAUDIO)
    drain(env, loop, now)
    assert sorted(fake.calls) == sorted(shas), "every source is tried, none is held back by a mute"
    assert noaudio_keys(env) == set(shas)
    assert signatures(env) == [] and fail_clip(env) == {}
    assert render_muted(env, sh) is None
    assert event_count(env) == THRESHOLD_PLUS


def test_no_audio_sources_across_several_campaigns_never_mute_either(env, loop, sh, pk, now):
    for i, cid in enumerate(("cr-a", "cr-b", "cr-c")):
        add_joined(env, cid, score=90.0 - i)
    shas = [s for cid in ("cr-a", "cr-b", "cr-c") for s in add_sources(env, cid, 3)]
    pk(default=NOAUDIO)
    drain(env, loop, now)
    assert noaudio_keys(env) == set(shas) and signatures(env) == [] and render_muted(env, sh) is None


def test_control_the_same_number_of_ordinary_failures_mutes_the_render_lane(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", THRESHOLD_PLUS)
    fake = pk(default="fault")
    drain(env, loop, now)
    rows = signatures(env)
    assert len(rows) == 1 and rows[0]["count"] == 3 and rows[0]["status"] == "muted", rows
    assert render_muted(env, sh) == rows[0]["sig"]
    assert len(fake.calls) == 3, "the lane is muted after three faults and the rest wait"
    assert noaudio_keys(env) == set()
    assert sum(int(v) for v in fail_clip(env).values()) == 3
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "a muted lane picks no clip job"
    assert len(shas) == THRESHOLD_PLUS


def test_no_audio_sources_neither_count_toward_nor_reset_the_count_of_real_faults(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 9)
    pk({**{s: NOAUDIO for s in shas[:5]}, **{s: "fault" for s in shas[5:]}})
    drain(env, loop, now)
    rows = signatures(env)
    assert len(rows) == 1 and rows[0]["count"] == 3 and rows[0]["status"] == "muted", rows
    assert noaudio_keys(env) <= set(shas[:5]), "only no-audio sources carry the verdict"
    assert sum(int(v) for v in fail_clip(env).values()) == 3, "only the three real faults are counted"


@pytest.mark.parametrize("text", NEIGHBOURS[:3], ids=["codec", "video-track", "decode"])
def test_a_near_miss_text_still_counts_and_mutes_through_the_heavy_job(env, loop, sh, pk, now, text):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 3)
    pk(default=f"error:{text}")
    drain(env, loop, now)
    rows = signatures(env)
    assert len(rows) == 1 and rows[0]["count"] == 3 and rows[0]["status"] == "muted", rows
    assert noaudio_keys(env) == set() and render_muted(env, sh) == rows[0]["sig"]


def test_a_no_audio_failure_is_never_sent_to_the_fixer(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 5)
    pk(default=NOAUDIO)
    drain(env, loop, now)
    assert env.rows("SELECT COUNT(*) FROM fix_signatures") == [(0,)]


# ================================================================================================================
# 3. selfheal.is_verdict
# ================================================================================================================
@pytest.mark.parametrize("text", NO_AUDIO_TEXTS, ids=[f"text{i}" for i in range(len(NO_AUDIO_TEXTS))])
def test_is_verdict_is_true_for_a_text_with_no_audio_track(sh, text):
    assert sh.is_verdict(text) is True, text


def test_is_verdict_is_true_for_the_live_failure_as_the_loop_sees_it(sh):
    assert sh.is_verdict("publikclip failed: this video has no audio track. publikclip needs speech to find moments.") is True


def test_control_is_verdict_is_true_for_the_no_speech_text(sh):
    assert sh.is_verdict("publikclip failed: No speech was found in the audio track of the source") is True


@pytest.mark.parametrize("text", [*NEIGHBOURS, "publikclip failed (exit 1): render crashed", "boom", "KeyError: 'segments'",
                                  "TimeoutError: render took too long", ""],
                         ids=lambda t: (t or "empty")[:24])
def test_is_verdict_is_false_for_neighbouring_and_ordinary_texts(sh, text):
    assert sh.is_verdict(text) is False, text
