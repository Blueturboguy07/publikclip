"""Property tests for the cover frame and the YouTube status line (ROUND-SPEC.md rules CV1, CV2, CV4).

Derandomized, modest example counts. Written from the spec and public contract only, without reading autoclip/src.
CV4 wait and CV5 (wait_processing over arbitrary status sequences) are checked here too. CV3 (a failing cover never changes the post) needs a fresh world per example, so it lives as a two-arm comparison in
test_post_cover.py instead of a sampled property here. CV5, CV6 and CV7 have no sampled-input form.
"""
from __future__ import annotations

import itertools
import math
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings, strategies as st

SETTINGS = dict(max_examples=120, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])

STATES = {"done", "processing", "uploading", "unknown"}
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def cover():
    from autoclip.post import cover as c

    return c


def youtube():
    from autoclip.post import youtube as y

    return y


# ------------------------------------------------------------------------------------------------ CV1
@settings(**SETTINGS)
@given(st.floats(allow_nan=True, allow_infinity=True))
def test_CV1_cover_time_over_every_float(d):
    c = cover()
    got = c.cover_time(d)
    assert isinstance(got, float)
    if math.isfinite(d) and d > 0:
        assert 0 <= got <= d
        assert got <= c.COVER_AT_SECONDS
        assert got == min(c.COVER_AT_SECONDS, d / 2)
    else:
        assert got == 0.0


@settings(**SETTINGS)
@given(st.floats(min_value=1e-6, max_value=10_000, allow_nan=False, allow_infinity=False),
       st.floats(min_value=1e-6, max_value=10_000, allow_nan=False, allow_infinity=False))
def test_CV1_a_longer_clip_never_gets_an_earlier_cover(a, b):
    c = cover()
    lo, hi = sorted((a, b))
    assert c.cover_time(lo) <= c.cover_time(hi)


def test_CV1_exhaustive_grid_of_durations_with_the_boundary_at_two_seconds():
    c = cover()
    for k in range(1, 3001):
        d = k / 1000
        got = c.cover_time(d)
        assert 0 <= got <= d and got <= 1.0 and got == min(1.0, d / 2), (d, got)
    assert c.cover_time(2.0) == 1.0 and c.cover_time(1.999) == 1.999 / 2


# ------------------------------------------------------------------------------------------------ CV2
def run_outcome():
    return st.fixed_dictionaries({
        "rc": st.one_of(st.sampled_from([0, 1, 2, 137, -9, 255]), st.integers(-300, 300)),
        "write": st.sampled_from(["none", "empty", "nonempty"]),
        "exc": st.sampled_from([None, OSError("x"), RuntimeError("x"), ValueError("x"), FileNotFoundError("x"),
                                TimeoutError("x"), KeyError("x")]),
        "preexisting": st.sampled_from(["none", "empty", "nonempty"]),
        "duration": st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.sampled_from([0.8, 12.0, 45.0])),
    })


def drive(o):
    """Run make_cover once against a fresh folder. Returns (result, run_calls, cover_file)."""
    with tempfile.TemporaryDirectory() as d:
        video = Path(d) / "clip.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)
        target = video.with_suffix(".cover.jpg")
        if o["preexisting"] != "none":
            target.write_bytes(JPEG if o["preexisting"] == "nonempty" else b"")
        calls = []

        def run(argv):
            calls.append(list(argv))
            if o["write"] != "none":
                for a in argv:
                    if str(a).endswith(".jpg"):
                        Path(str(a)).write_bytes(JPEG if o["write"] == "nonempty" else b"")
            if o["exc"] is not None:
                raise o["exc"]
            return o["rc"]

        result = cover().make_cover(video, o["duration"], run=run)
        exists = target.exists()
        size = target.stat().st_size if exists else 0
        return result, calls, target, exists, size


@settings(**SETTINGS)
@given(run_outcome())
def test_CV2_make_cover_never_raises_and_a_path_means_a_non_empty_file(o):
    result, calls, target, exists, size = drive(o)  # an exception here is the failure
    if result is not None:
        assert Path(result) == target
        assert exists and size > 0
    if o["preexisting"] == "nonempty":
        assert calls == [] and result is not None and Path(result) == target
    else:
        assert len(calls) >= 1, "no usable cover exists, so ffmpeg must be asked"
    if o["preexisting"] != "nonempty" and o["write"] != "nonempty":
        assert result is None


@settings(**SETTINGS)
@given(run_outcome())
def test_CV2_a_clean_success_gives_the_path(o):
    o = dict(o, rc=0, exc=None, write="nonempty", preexisting="none")
    result, calls, target, exists, size = drive(o)
    assert result is not None and Path(result) == target and size > 0
    assert len(calls) == 1


def test_CV2_exhaustive_outcomes_of_the_runner():
    for rc, exc, write, pre in itertools.product(
            [0, 1, -9], [None, OSError("x"), RuntimeError("x")], ["none", "empty", "nonempty"],
            ["none", "empty", "nonempty"]):
        o = dict(rc=rc, exc=exc, write=write, preexisting=pre, duration=12.0)
        result, calls, target, exists, size = drive(o)
        if pre == "nonempty":
            assert calls == [] and Path(result) == target, o
        elif write != "nonempty":
            assert result is None, o
        elif rc == 0 and exc is None:
            assert result is not None and Path(result) == target, o
        if result is not None:
            assert exists and size > 0, o


# ------------------------------------------------------------------------------------------------ CV4
FRAGMENTS = ["will begin", "checks complete", "checking", "processing", "complete", "completed", "completes",
             "finished processing", "uploading", "upload complete", "no issues found", "3 minutes left", "hd",
             "video upload complete", "video processing", "45 seconds left", "1 hour left", "Processing up to HD"]
TIME_LEFT = re.compile(r"\b(second|seconds|minute|minutes|hour|hours) left\b")


def oracle(text: str) -> str:
    """B1 with B1b: lower case, whitespace collapsed, first match wins."""
    n = " ".join(text.lower().split())
    if "will begin" in n:
        return "processing"
    if "checks complete" in n:
        return "done"
    if "checking" in n:
        return "done"
    rest = n.replace("upload complete", "")  # B1b: the phrase is ignored before looking for the word complete
    if "processing" in rest and re.search(r"\bcomplete(d)?\b", rest) and not TIME_LEFT.search(rest):
        return "done"
    if "finished processing" in n:
        return "done"
    if "processing" in n:
        return "processing"
    if "uploading" in n or "upload complete" in n:
        return "uploading"
    return "unknown"


# letters, spaces and light punctuation: no digits or underscore, so "whole word" is unambiguous
LETTERS = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ .,:\t\n", max_size=40)


@settings(**SETTINGS)
@given(st.text())
def test_CV4_processing_state_is_total_over_any_text(s):
    assert youtube().processing_state(s) in STATES


@settings(**SETTINGS)
@given(LETTERS)
def test_CV4_B1_matches_the_ordered_rules_on_ascii_text(s):
    assert youtube().processing_state(s) == oracle(s)


@settings(**SETTINGS)
@given(st.lists(st.sampled_from(FRAGMENTS), max_size=5),
       st.sampled_from(["lower", "upper", "title", "swap"]),
       st.sampled_from([" ... ", ". ", " ", " | ", "   ", "\n"]),
       LETTERS, LETTERS)
def test_CV4_B1_status_lines_built_from_the_phrases(parts, casing, glue, pre, post):
    text = pre + glue.join(parts) + post
    text = {"lower": str.lower, "upper": str.upper, "title": str.title, "swap": str.swapcase}[casing](text)
    assert youtube().processing_state(text) == oracle(text)


def test_CV4_B1_every_subset_of_the_phrases_in_four_casings_and_two_gluings():
    fn = youtube().processing_state
    for r in range(len(FRAGMENTS) + 1):
        if r > 4:
            break
        for combo in itertools.combinations(FRAGMENTS, r):
            for glue in (" ... ", "  \n "):
                base = glue.join(combo)
                for text in (base, base.upper(), base.title(), base.swapcase()):
                    assert fn(text) == oracle(text), repr(text)


def test_CV4_B1_the_eight_real_lines_and_the_four_multi_line_panels():
    fn = youtube().processing_state
    for line, state in [
        ("Upload complete ... Processing will begin shortly", "processing"),
        ("Checks will begin when SD processing completes", "processing"),
        ("Processing up to HD ... 3 minutes left", "processing"),
        ("Processing up to HD ... Complete", "done"),
        ("Checking 0% ... 10 minutes left", "done"),
        ("Checks complete. No issues found.", "done"),
        ("Uploading 45% ... 2 minutes left", "uploading"),
        ("", "unknown"),
        ("Video upload complete\nVideo processing\nProcessing up to HD ... 3 minutes left", "processing"),
        ("Video upload complete\nVideo processing\nProcessing up to HD ... Complete", "done"),
        ("Video upload complete", "uploading"),
        ("Upload complete\nProcessing up to SD ... 45 seconds left", "processing"),
    ]:
        assert fn(line) == state == oracle(line), line


# ------------------------------------------------------------------------------------------------ CV4 wait, CV5
class _Time:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def clock(self):
        return self.t

    def sleep(self, s=0, *_a, **_k):
        self.sleeps.append(float(s))
        assert len(self.sleeps) < 20000, "wait_processing never stopped"
        self.t += float(s)


RAISE = object()
LINES = ["Uploading 43% ... 2 minutes left", "Upload complete ... Processing will begin shortly",
         "Processing up to HD ... 3 minutes left", "Checks complete. No issues found.", "Processing complete",
         "Finished processing", "", "Draft saved"]


def run_wait(seq, limit):
    ft = _Time()
    reads = []
    seq = list(seq) or [""]

    def read_status(page):
        item = seq[min(len(reads), len(seq) - 1)]
        reads.append((ft.t, item))
        if item is RAISE:
            raise RuntimeError("gone")
        return item

    notes = youtube().wait_processing(object(), Path(tempfile.gettempdir()), limit_seconds=limit, clock=ft.clock,
                                      sleep=ft.sleep, read_status=read_status)
    return notes, ft, reads


def check_wait(seq, limit):
    ps = youtube().processing_state
    notes, ft, reads = run_wait(seq, limit)
    state = lambda item: "unknown" if item is RAISE else ps(item)  # noqa: E731
    at_publish = [n for n in notes if n.startswith("processing at publish:")]
    limit_note = [n for n in notes if n.startswith("published before processing finished")]
    assert len(at_publish) == 1 and len(limit_note) <= 1 and len(notes) == len(at_publish) + len(limit_note), notes
    last_state = state(reads[-1][1])
    assert at_publish == [f"processing at publish: {last_state}"], (notes, last_state)
    early_done = [i for i, (t, item) in enumerate(reads) if state(item) == "done" and t < limit]
    if early_done:
        # the wait stops at the first done reading, with no limit note and no sleep beyond it
        assert early_done[0] == len(reads) - 1, "kept polling after a done reading"
        assert limit_note == []
        assert len(ft.sleeps) == len(reads) - 1
        if len(reads) == 1:
            assert ft.sleeps == []  # CV5
    elif not any(state(item) == "done" for _, item in reads):
        assert limit_note == [f"published before processing finished ({last_state})"], (notes, reads)
        assert ft.t >= limit
        assert ft.t <= limit + max(ft.sleeps)
    # a done reading only at or after the limit is not specified: nothing is asserted for it


@settings(**SETTINGS)
@given(st.lists(st.one_of(st.sampled_from(LINES), st.text(max_size=30), st.just(RAISE)), max_size=8),
       st.sampled_from([1, 30, 600]))
def test_CV4_wait_limit_note_appears_exactly_when_no_reading_before_the_limit_was_done(seq, limit):
    check_wait(seq, limit)


@settings(**SETTINGS)
@given(st.lists(st.sampled_from(LINES), min_size=1, max_size=4))
def test_CV5_a_first_reading_of_done_never_sleeps(tail):
    notes, ft, reads = run_wait(["Checks complete. No issues found."] + tail, 600)
    assert ft.sleeps == [] and len(reads) == 1
    assert notes == ["processing at publish: done"]


def test_CV4_wait_exhaustive_sequences_of_up_to_three_readings():
    pool = ["Processing up to HD ... 3 minutes left", "Checks complete. No issues found.", "Uploading 5%", "", RAISE]
    for n in range(0, 4):
        for seq in itertools.product(pool, repeat=n):
            check_wait(list(seq), 600)
            check_wait(list(seq), 1)


def test_CV4_B1b_a_time_left_phrase_means_still_processing_unless_an_earlier_rule_fires():
    fn = youtube().processing_state
    for unit in ("second", "seconds", "minute", "minutes", "hour", "hours"):
        assert fn(f"Processing up to HD ... Complete, 3 {unit} left") == "processing", unit
        assert fn(f"Checking 0% ... 3 {unit} left") == "done", unit
        assert fn(f"Checks will begin ... 3 {unit} left") == "processing", unit
    assert fn("Processing up to HD ... Complete, 3 minutes later") == "done"
    assert fn("Processing up to HD ... Complete, leftover") == "done"


def test_CV4_B1b_upload_complete_alone_does_not_make_a_processing_panel_done():
    fn = youtube().processing_state
    assert fn("Upload complete\nProcessing up to SD") == "processing"
    assert fn("Video upload complete\nVideo processing") == "processing"
    assert fn("UPLOAD\nCOMPLETE\nProcessing") == "processing"
    assert fn("Upload complete\nProcessing complete") == "done"
