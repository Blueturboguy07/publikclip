"""Generated-input properties SV1, SV2, SV3 for "No candidate moments found" (derandomized).

Written from ROUND-SPEC.md only. M = "no candidate moments found", matched case-insensitively as a substring.

  SV1  for every engine error text e: clip raises NoSpeech iff one of the four markers is in lower(e).
  SV2  for each n in 1..6 (explicit, any mix of the two real messages): n sources in a row failing with M leave the
       render lane unmuted and record no muting signature.
  SV3  for every set of muting signatures, with and without a V or U release marker in the recorded text,
       selfheal.release_verdict_mutes releases exactly those matching V or U (any case, including "no clip",
       "no music clip" and "no action clip" passed the profile rules), leaves near misses such as "profile rules"
       and "no usable clip" untouched, and a second call returns [].
"""
from __future__ import annotations

import itertools
import subprocess  # noqa: F401  (the fake publikclip replaces subprocess.Popen)
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from loopclock import FakeClock
from loopkit import utcnow  # noqa: F401  (importing it installs the fixed midday clock the loop suites need)
from selfimprovekit import NOW, insert_signature, set_status, sig_row

from test_source_verdicts import (  # noqa: F401
    _plenty_of_disk, add_joined, add_sources, env, fail_clip, kv, loop, nospeech_keys, now, pk, render_muted,
    run_pipeline, sh, signatures)

M = "no candidate moments found"
VERDICT_MARKERS = (
    "no speech was found",
    "no audio track",
    "no candidate produced a scoreable transcript",
    M,
)
SV3_V_MARKERS = (
    *VERDICT_MARKERS,
    "no dialogue for this campaign",
)
PROFILE_VERDICT_MARKER = "clip passed the profile rules"
PROFILE_VERDICT_PHRASES = (
    "no clip passed the profile rules",
    "no music clip passed the profile rules",
    "no action clip passed the profile rules",
)
PROFILE_NEAR_MISSES = (
    "profile rules",
    "no usable clip",
    "passed the profile",
    "clip passed the rules",
)
RELEASE_MARKERS = (*SV3_V_MARKERS, PROFILE_VERDICT_MARKER)  # SV3: V or U releases
REAL_MESSAGES = (
    "No candidate moments found \u2014 the video may be too short or too quiet.",
    "No candidate moments found: no usable music moments in the audio.",
)
NEAR_MISSES = (
    "no candidate moment found",
    "candidate moments found",
    "no candidate moments",
    "no candidate moments were found",
    "no speech was",
    "no audio",
    "no candidate produced a transcript",
    "no candidate found",
)

SETTINGS = dict(max_examples=60, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

ASCII = st.characters(min_codepoint=32, max_codepoint=126)
FILLER = st.text(alphabet=ASCII, max_size=30)
CASING = st.sampled_from(["asis", "lower", "upper", "title", "swap"])


def recase(text: str, how: str) -> str:
    return {"asis": text, "lower": text.lower(), "upper": text.upper(), "title": text.title(),
            "swap": text.swapcase()}[how]


@st.composite
def engine_texts(draw):
    """Filler around an optional marker (any case), a real message, or a near miss."""
    piece = draw(st.one_of(
        st.just(""),
        st.sampled_from(VERDICT_MARKERS),
        st.sampled_from(REAL_MESSAGES),
        st.sampled_from(NEAR_MISSES),
    ))
    return draw(FILLER) + recase(piece, draw(CASING)) + draw(FILLER)


def has_any(text: str, markers) -> bool:
    low = text.lower()
    return any(m in low for m in markers)


# ----------------------------------------------------------------------------------------------------------
# SV1
# ----------------------------------------------------------------------------------------------------------
def test_sv1_verdict_iff_one_of_the_four_markers_is_a_case_insensitive_substring(env, pk, tmp_path):
    import autoclip.clip as clip

    fake = pk(default="ok")
    seen = {"verdict": 0, "fault": 0, "new": 0}

    @settings(**SETTINGS)
    @given(text=engine_texts())
    def check(text):
        fake.default = f"error:{text}"
        try:
            run_pipeline(env, tmp_path)
        except clip.NoSpeech as exc:
            raised = exc
        except RuntimeError as exc:
            raised = exc
        else:
            raise AssertionError(f"an engine failure must raise, text={text!r}")
        is_verdict = isinstance(raised, clip.NoSpeech)
        assert is_verdict == has_any(text, VERDICT_MARKERS), (text, raised)
        if is_verdict:
            assert isinstance(raised, clip.SourceVerdict)
            seen["verdict"] += 1
            seen["new"] += int(M in text.lower())
        else:
            assert not isinstance(raised, clip.SourceVerdict) or isinstance(raised, clip.NoUsableClip)
            seen["fault"] += 1

    check()
    # the strategy must reach both sides, and the new marker, or the property proves nothing
    assert seen["verdict"] > 0 and seen["fault"] > 0 and seen["new"] > 0, seen


# ----------------------------------------------------------------------------------------------------------
# SV2
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6])
def test_sv2_n_sources_in_a_row_with_the_marker_never_mute_the_render_lane(env, loop, sh, pk, monkeypatch, n):
    clock = FakeClock(NOW).install(monkeypatch)
    fake = pk(default="ok")
    counter = itertools.count()

    @settings(max_examples=15, deadline=None, derandomize=True,
              suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
    @given(texts=st.lists(st.tuples(st.sampled_from(REAL_MESSAGES), CASING, FILLER), min_size=n, max_size=n))
    def check(texts):
        cid = f"cr-sv2-{next(counter)}"
        add_joined(env, cid, score=90)
        shas = add_sources(env, cid, n)
        for sha, (msg, how, filler) in zip(shas, texts):
            fake.behaviours[sha] = f"error:{filler.replace(chr(10), ' ')}{recase(msg, how)}"
        before = len(fake.calls)

        for _ in range(n):
            loop.heavy_job(env.cfg)
            clock.advance(timedelta(minutes=3))

        assert fake.calls[before:] == shas
        assert set(shas) <= nospeech_keys(env)
        assert fail_clip(env) == {}
        assert signatures(env) == []
        assert render_muted(env, sh) is None

    check()


# ----------------------------------------------------------------------------------------------------------
# SV3
# ----------------------------------------------------------------------------------------------------------
MUTING = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")
LANES = ("render", "post:instagram", "post:youtube")


def matches_u(text: str) -> bool:
    return PROFILE_VERDICT_MARKER in text.lower()


def matches_sv3(text: str) -> bool:
    return has_any(text, SV3_V_MARKERS) or matches_u(text)


@st.composite
def recorded_texts(draw):
    kind = draw(st.sampled_from(["v_marker", "u_marker", "near", "u_near", "plain"]))
    if kind == "v_marker":
        piece = draw(st.sampled_from([*SV3_V_MARKERS, *REAL_MESSAGES]))
    elif kind == "u_marker":
        phrase = draw(st.sampled_from(PROFILE_VERDICT_PHRASES))
        suffix = draw(st.sampled_from([
            "",
            " (clip 0: dark_or_silent_window; clip 1: dark_or_silent_window).",
            " (clip 0: originality_two_layer_share)",
        ]))
        piece = phrase + suffix
    elif kind == "near":
        piece = draw(st.sampled_from(NEAR_MISSES))
    elif kind == "u_near":
        piece = draw(st.sampled_from(PROFILE_NEAR_MISSES))
    else:
        piece = draw(st.sampled_from(["render crashed in the hook stage", "ffmpeg segfault during render",
                                      "timeout <n>ms exceeded", ""]))
    return draw(FILLER) + recase(piece, draw(CASING)) + draw(FILLER)


def test_sv3_release_set_equals_exactly_the_signatures_with_a_marker(env, sh):
    seen = {
        "released": 0,
        "kept": 0,
        "v_released": 0,
        "u_released": 0,
        "u_phrases": set(),
        "u_near_kept": set(),
    }

    @settings(**SETTINGS)
    @given(rows=st.lists(st.tuples(recorded_texts(), st.sampled_from(MUTING), st.sampled_from(LANES)),
                         min_size=0, max_size=8))
    def check(rows):
        env.conn.execute("DELETE FROM fix_signatures")
        env.conn.commit()
        expected, kept = set(), {}
        for i, (text, status, lane) in enumerate(rows):
            sig = f"{i:012x}"
            insert_signature(env.conn, sig, stage="render", lane=lane, status=status, count=3, muted_at=NOW)
            set_status(env.conn, sig, status, error_type="RuntimeError", error_norm=text)
            low = text.lower()
            if matches_sv3(text):
                expected.add(sig)
                if has_any(text, SV3_V_MARKERS):
                    seen["v_released"] += 1
                if matches_u(text):
                    seen["u_released"] += 1
                    for phrase in PROFILE_VERDICT_PHRASES:
                        if phrase in low:
                            seen["u_phrases"].add(phrase)
            else:
                kept[sig] = dict(sig_row(env.conn, sig))
                for miss in PROFILE_NEAR_MISSES:
                    if miss in low:
                        seen["u_near_kept"].add(miss)

        released = sh.release_verdict_mutes(env.conn, env.cfg)

        assert sorted(released) == sorted(expected)
        assert len(released) == len(set(released))
        for sig in expected:
            assert sig_row(env.conn, sig)["status"] == "verified"
        for sig, row in kept.items():
            assert dict(sig_row(env.conn, sig)) == row
        assert sh.release_verdict_mutes(env.conn, env.cfg) == []
        for sig in expected:
            assert sig_row(env.conn, sig)["status"] == "verified"
        seen["released"] += len(expected)
        seen["kept"] += len(kept)

    check()
    assert seen["released"] > 0 and seen["kept"] > 0, seen
    assert seen["v_released"] > 0 and seen["u_released"] > 0, seen
    assert seen["u_phrases"] == set(PROFILE_VERDICT_PHRASES), seen
    assert {"profile rules", "no usable clip"} <= seen["u_near_kept"], seen
