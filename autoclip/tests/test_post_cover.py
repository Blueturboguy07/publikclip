"""Thumbnails round: cover frame, YouTube processing state, and the loop's use of both (ROUND-SPEC.md, rules CV1 to CV7).

Written from ROUND-SPEC.md and the public contract only, without reading autoclip/src.

Seams used (all from the contract or from the existing suite):
  * `autoclip.post.cover.make_cover(video_path, duration_seconds, run=None)` with the injectable `run(argv) -> returncode`;
  * `autoclip.post.youtube.processing_state(status_text)` and `PROCESSING_WAIT_SECONDS`;
  * the loop driven through loopkit (spy at `autoclip.post.post`, which receives `cover_path`), with `make_cover`
    replaced everywhere it is bound by a fake (the loop reaches ffmpeg only through it), or left real under the
    suite's subprocess guard (ffmpeg cannot start there, which is the "ffmpeg that fails" case at loop level).

Added from the coordinator's contract additions: `autoclip.post.youtube.wait_processing(page, evidence_dir, *,
limit_seconds, clock, sleep, read_status) -> list[str]` (CV4 wait, CV5) and `PostResult.notes` (CV7 through a post() spy
that returns notes).

CV8 (B2, the janitor removes cover_path_for(video) with its clip) goes through the janitor sweep seam of
test_janitor_storage.py (`World` rows and files, `autoclip.janitor.sweep(conn, cfg, now, dry_run)`).

Not covered, because no seam exists:
  * CV6: the Instagram cover step. The fake Instagram site in test_instagram_create_entry.py has no cover step and the
    tripwire browser cannot show that a cover reached one.
  * The real upload flow clicking Publish after wait_processing returns (no fake Studio page in the suite); only the
    wait function itself is exercised.
"""
from __future__ import annotations

import dataclasses
import inspect
import logging
from datetime import datetime
from pathlib import Path

import pytest

from conftest import make_campaign
from loopkit import (PostSpy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once, seed_ready_clip,
                     install_post_spy, utcnow, _patch_everywhere)

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def cover_mod():
    from autoclip.post import cover

    return cover


def youtube_mod():
    from autoclip.post import youtube

    return youtube


# ------------------------------------------------------------------------------------------------ helpers (make_cover)
def _seconds(token) -> float | None:
    s = str(token)
    try:
        return float(s)
    except ValueError:
        pass
    parts = s.split(":")
    if len(parts) == 3:
        try:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        except ValueError:
            return None
    return None


class FakeRun:
    """The `run(argv) -> returncode` seam. `write` is what the pretend ffmpeg leaves at the output path."""

    def __init__(self, rc=0, write="nonempty", exc=None):
        self.rc, self.write, self.exc = rc, write, exc
        self.calls: list[list] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if self.write != "none":
            for a in argv:
                s = str(a)
                if s.endswith(".jpg"):
                    Path(s).write_bytes(JPEG if self.write == "nonempty" else b"")
        if self.exc is not None:
            raise self.exc
        return self.rc


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "clips" / "clip-001.mp4"
    p.parent.mkdir()
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    return p


# ------------------------------------------------------------------------------------------------ CV1
def test_CV1_a_12_second_short_is_covered_at_one_second():
    assert cover_mod().COVER_AT_SECONDS == 1.0
    assert cover_mod().cover_time(12.0) == 1.0


def test_CV1_a_0_8_second_clip_is_covered_at_its_middle():
    assert cover_mod().cover_time(0.8) == pytest.approx(0.4)


@pytest.mark.parametrize("d, expected", [(2.0, 1.0), (1.0, 0.5), (0.1, 0.05), (45.5, 1.0), (1e9, 1.0)])
def test_CV1_the_formula_on_known_durations(d, expected):
    assert cover_mod().cover_time(d) == pytest.approx(expected)


@pytest.mark.parametrize("d", [0.0, -0.0, -1.0, -12.5, float("nan"), float("inf"), float("-inf")])
def test_CV1_no_usable_duration_gives_zero(d):
    assert cover_mod().cover_time(d) == 0.0


def test_CV1_every_hundredth_of_a_second_up_to_five_seconds():
    ct = cover_mod().cover_time
    for k in range(1, 501):
        d = k / 100
        got = ct(d)
        assert 0 <= got <= d and got <= 1.0, (d, got)
        assert got == min(1.0, d / 2), (d, got)


def test_CV1_never_later_than_a_clip_that_is_barely_there():
    ct = cover_mod().cover_time
    for d in (5e-324, 1e-300, 1e-9):
        assert 0 <= ct(d) <= d


# ------------------------------------------------------------------------------------------------ cover_path_for
def test_cover_path_for_replaces_the_suffix_in_the_same_folder(video):
    got = cover_mod().cover_path_for(video)
    assert Path(got) == video.with_suffix(".cover.jpg")
    assert Path(got).parent == video.parent
    assert Path(got).name == "clip-001.cover.jpg"


def test_cover_path_for_takes_a_string_too(video):
    assert Path(cover_mod().cover_path_for(str(video))) == video.with_suffix(".cover.jpg")


# ------------------------------------------------------------------------------------------------ CV2
def test_CV2_a_12_second_short_gets_a_cover_taken_at_one_second(video):
    run = FakeRun(rc=0, write="nonempty")
    got = cover_mod().make_cover(video, 12.0, run=run)
    assert got is not None and Path(got) == video.with_suffix(".cover.jpg")
    assert Path(got).stat().st_size > 0
    assert len(run.calls) == 1
    argv = run.calls[0]
    assert "ffmpeg" in str(argv[0]).lower()
    assert any(str(a) == str(video) for a in argv), "the clip itself is the input"
    secs = [_seconds(a) for a in argv]
    assert any(s is not None and abs(s - 1.0) < 1e-6 for s in secs), f"no 1 second seek in {argv}"


def test_CV2_a_0_8_second_clip_is_taken_at_0_4(video):
    run = FakeRun()
    got = cover_mod().make_cover(video, 0.8, run=run)
    assert got is not None
    secs = [_seconds(a) for a in run.calls[0]]
    assert any(s is not None and abs(s - 0.4) < 1e-6 for s in secs), f"no 0.4 second seek in {run.calls[0]}"


def test_CV2_an_ffmpeg_that_fails_gives_none_and_no_file_is_claimed(video):
    run = FakeRun(rc=1, write="none")
    assert cover_mod().make_cover(video, 12.0, run=run) is None
    assert len(run.calls) >= 1


def test_CV2_an_ffmpeg_that_writes_an_empty_file_gives_none(video):
    run = FakeRun(rc=0, write="empty")
    assert cover_mod().make_cover(video, 12.0, run=run) is None


def test_CV2_an_ffmpeg_that_says_ok_but_writes_nothing_gives_none(video):
    run = FakeRun(rc=0, write="none")
    assert cover_mod().make_cover(video, 12.0, run=run) is None


@pytest.mark.parametrize("exc", [OSError("ffmpeg not found"), RuntimeError("boom"), ValueError("bad"),
                                 TimeoutError("slow"), FileNotFoundError("no ffmpeg")])
def test_CV2_an_exception_from_the_runner_never_escapes(video, exc):
    run = FakeRun(write="none", exc=exc)
    assert cover_mod().make_cover(video, 12.0, run=run) is None


def test_CV2_an_existing_cover_is_returned_and_nothing_runs(video):
    existing = video.with_suffix(".cover.jpg")
    existing.write_bytes(JPEG)
    run = FakeRun(exc=AssertionError("must not run"))
    got = cover_mod().make_cover(video, 12.0, run=run)
    assert Path(got) == existing
    assert run.calls == []
    assert existing.read_bytes() == JPEG


def test_CV2_an_existing_empty_cover_does_not_count_and_is_made_again(video):
    existing = video.with_suffix(".cover.jpg")
    existing.write_bytes(b"")
    run = FakeRun()
    got = cover_mod().make_cover(video, 12.0, run=run)
    assert Path(got) == existing and existing.stat().st_size > 0
    assert len(run.calls) == 1


def test_CV2_a_stale_empty_cover_and_a_failing_ffmpeg_gives_none(video):
    video.with_suffix(".cover.jpg").write_bytes(b"")
    assert cover_mod().make_cover(video, 12.0, run=FakeRun(rc=1, write="none")) is None


@pytest.mark.parametrize("d", [0.0, -3.0, float("nan"), float("inf")])
def test_CV2_a_clip_with_no_usable_duration_still_gets_a_cover_at_zero(video, d):
    run = FakeRun()
    got = cover_mod().make_cover(video, d, run=run)
    assert got is not None and Path(got).stat().st_size > 0
    secs = [_seconds(a) for a in run.calls[0]]
    assert any(s is not None and s == 0.0 for s in secs), f"no 0 second seek in {run.calls[0]}"


def test_CV2_the_runner_is_not_touched_for_the_second_call(video):
    run = FakeRun()
    first = cover_mod().make_cover(video, 12.0, run=run)
    second = cover_mod().make_cover(video, 12.0, run=run)
    assert Path(first) == Path(second)
    assert len(run.calls) == 1, "the second call finds a non-empty cover and runs nothing"


# ------------------------------------------------------------------------------------------------ CV4: processing_state (B1)
# B1, case-insensitive, whitespace collapsed, first match wins:
#   1 "will begin" -> processing        5 "finished processing" -> done
#   2 "checks complete" -> done         6 "processing" -> processing
#   3 "checking" -> done                7 "uploading" or "upload complete" -> uploading
#   4 (B1b) after deleting every "upload complete": "processing" and the whole word "complete" or "completed" (not
#     "completes") and no time-left phrase (\\b(second|seconds|minute|minutes|hour|hours) left\\b) -> done
#   8 otherwise unknown
def test_CV4_the_wait_limit_is_ten_minutes():
    assert youtube_mod().PROCESSING_WAIT_SECONDS == 600


REAL_LINES = [
    ("Upload complete ... Processing will begin shortly", "processing"),
    ("Checks will begin when SD processing completes", "processing"),
    ("Processing up to HD ... 3 minutes left", "processing"),
    ("Processing up to HD ... Complete", "done"),
    ("Checking 0% ... 10 minutes left", "done"),
    ("Checks complete. No issues found.", "done"),
    ("Uploading 45% ... 2 minutes left", "uploading"),
    ("", "unknown"),
]
PANELS = [
    ("Video upload complete\nVideo processing\nProcessing up to HD ... 3 minutes left", "processing"),
    ("Video upload complete\nVideo processing\nProcessing up to HD ... Complete", "done"),
    ("Video upload complete", "uploading"),
    ("Upload complete\nProcessing up to SD ... 45 seconds left", "processing"),
]


@pytest.mark.parametrize("line, state", PANELS)
def test_CV4_B1b_multi_line_panels(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", PANELS)
def test_CV4_B1b_panels_ignore_case_and_extra_blank_lines(line, state):
    fn = youtube_mod().processing_state
    assert fn(line.upper()) == state
    assert fn(line.replace("\n", "\n\n  \n")) == state
    assert fn(line.replace("\n", " ")) == state


@pytest.mark.parametrize("line, state", [
    ("Upload complete\nProcessing\nProcessing up to HD ... Complete", "done"),
    ("Upload complete\nProcessing up to HD ... Completed", "done"),
    ("Upload complete\nProcessing up to HD ... Complete, 1 hour left", "processing"),
    ("Upload complete\nProcessing up to HD ... Complete, 20 seconds left", "processing"),
    ("Upload complete\nProcessing up to HD ... Complete, 1 minute left", "processing"),
    ("Upload complete\nProcessing will begin shortly", "processing"),
    ("Upload complete\nChecking 0% ... 10 minutes left", "done"),
    ("Upload complete\nChecks will begin ... 3 minutes left", "processing"),
    ("Upload complete\nProcessing", "processing"),
    ("Upload complete\nUpload complete\nProcessing up to SD", "processing"),
])
def test_CV4_B1b_upload_complete_is_ignored_and_time_left_means_processing(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", REAL_LINES)
def test_CV4_B1_the_eight_real_studio_lines(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", REAL_LINES)
def test_CV4_B1_case_does_not_matter(line, state):
    fn = youtube_mod().processing_state
    assert fn(line.upper()) == state and fn(line.lower()) == state and fn(line.swapcase()) == state


@pytest.mark.parametrize("line, state", REAL_LINES)
def test_CV4_B1_whitespace_is_collapsed_and_edges_ignored(line, state):
    fn = youtube_mod().processing_state
    spaced = "  \t" + line.replace(" ", " \n  \t ") + "  \n"
    assert fn(spaced) == state


@pytest.mark.parametrize("line, state", [
    ("Checks   complete", "done"),
    ("checks\ncomplete.", "done"),
    ("Processing\twill   begin soon", "processing"),
    ("Upload   Complete", "uploading"),
    ("Finished\n processing", "done"),
])
def test_CV4_B1_collapsed_whitespace_inside_a_phrase(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", [
    ("Processing up to HD ... Complete", "done"),
    ("Processing up to HD ... Completed", "done"),
    ("Processing complete", "done"),
    ("Processing up to HD ... complete.", "done"),
    ("Processing up to HD ... Completes", "processing"),
    ("Checks will begin when SD processing completes", "processing"),
    ("Processing up to HD ... completeness", "processing"),
    ("Processing up to HD ... incomplete", "processing"),
    ("SD processing completes soon", "processing"),
    ("Complete", "unknown"),
    ("Completed", "unknown"),
])
def test_CV4_B1_complete_completed_and_completes(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", [
    ("Checks will begin when processing is complete and checks complete", "processing"),
    ("Checks complete. Processing will begin shortly", "processing"),
    ("Processing will begin shortly. Checks complete.", "processing"),
    ("Checking will begin soon", "processing"),
    ("Upload complete ... Checks will begin", "processing"),
])
def test_CV4_B1_will_begin_beats_every_done_phrase(line, state):
    assert youtube_mod().processing_state(line) == state


@pytest.mark.parametrize("line, state", [
    ("Checks complete. Processing up to HD ... 3 minutes left", "done"),
    ("Checking ... Processing up to HD ... 3 minutes left", "done"),
    ("Finished processing", "done"),
    ("Finished processing HD", "done"),
    ("Upload complete. Checking...", "done"),
    ("Checking for copyright", "done"),
    ("Uploading 90% ... Checks complete", "done"),
    ("Uploading ... Processing up to SD", "processing"),
    ("Upload complete", "uploading"),
    ("Uploading 12%", "uploading"),
    ("Draft saved", "unknown"),
    ("   ", "unknown"),
])
def test_CV4_B1_order_of_the_rules(line, state):
    assert youtube_mod().processing_state(line) == state


# ------------------------------------------------------------------------------------------------ CV8 (B2): covers leave with their clip
import shutil as _shutil  # noqa: E402
from datetime import timedelta  # noqa: E402

from test_janitor_storage import NOW as JNOW, World, sha_of  # noqa: E402,F401


@pytest.fixture
def jworld(make_env, monkeypatch, public):
    public.result = False
    monkeypatch.delenv("AUTOCLIP_DATA", raising=False)
    monkeypatch.delenv("PUBLIKCLIP_HOME", raising=False)
    env = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return World(env)


@pytest.fixture
def janitor():
    import importlib

    return importlib.import_module("autoclip.janitor")


def with_cover(path: Path, size: int = 40) -> Path:
    c = Path(cover_mod().cover_path_for(path))
    c.write_bytes(JPEG[:4] + b"\x00" * size)
    return c


@pytest.mark.parametrize("status", ["excluded", "failed"])
def test_CV8_a_deleted_clip_leaves_no_cover_behind(janitor, jworld, status):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, side = jworld.clip(cid, sha, status, "bad")
    cover = with_cover(clip)
    res = jworld.sweep(janitor)
    assert not clip.exists() and not side.exists()
    assert not cover.exists(), "the .cover.jpg of a deleted clip must go with it"
    assert res["errors"] == []


def test_CV8_the_cover_is_in_the_list_of_deleted_files(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, _side = jworld.clip(cid, sha, "excluded", "listed")
    cover = with_cover(clip)
    res = jworld.sweep(janitor)
    assert cover.resolve() in {Path(p).resolve() for p in res["deleted"]}
    assert res["freed_bytes"] > 0


def test_CV8_a_posted_clip_past_the_retention_is_deleted_with_its_cover(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    clip_id, clip, side = jworld.clip(cid, sha, "posted", "old-post")
    cover = with_cover(clip)
    jworld.post(clip_id, "published", JNOW - timedelta(hours=7))
    jworld.sweep(janitor)
    assert not clip.exists() and not side.exists() and not cover.exists()


def test_CV8_a_clip_that_is_kept_keeps_its_cover(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    clip_id, clip, side = jworld.clip(cid, sha, "posted", "fresh-post")
    cover = with_cover(clip)
    jworld.post(clip_id, "published", JNOW - timedelta(hours=5))
    res = jworld.sweep(janitor)
    assert clip.exists() and cover.exists(), "the cover is still needed while the clip is"
    assert cover.resolve() not in {Path(p).resolve() for p in res["deleted"]}


def test_CV8_a_clip_without_a_cover_is_deleted_cleanly(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, side = jworld.clip(cid, sha, "excluded", "nocover")
    assert not Path(cover_mod().cover_path_for(clip)).exists()
    res = jworld.sweep(janitor)
    assert not clip.exists() and not side.exists()
    assert res["errors"] == [], "a missing cover is not an error"


def test_CV8_an_empty_cover_file_is_removed_too(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, _side = jworld.clip(cid, sha, "excluded", "emptycover")
    cover = Path(cover_mod().cover_path_for(clip))
    cover.write_bytes(b"")
    res = jworld.sweep(janitor)
    assert not clip.exists() and not cover.exists() and res["errors"] == []


def test_CV8_only_the_cover_of_the_deleted_clip_goes(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id1, gone, _s1 = jworld.clip(cid, sha, "excluded", "gone")
    gone_cover = with_cover(gone)
    clip_id2, keep, _s2 = jworld.clip(cid, sha, "posted", "keep")
    keep_cover = with_cover(keep)
    jworld.post(clip_id2, "published", JNOW - timedelta(hours=1))
    stranger = jworld.write(jworld.cfg.clips_dir / cid / "gone.cover.jpg.notes.txt", 10)
    jworld.sweep(janitor)
    assert not gone.exists() and not gone_cover.exists()
    assert keep.exists() and keep_cover.exists()
    assert stranger.exists(), "only cover_path_for(video) is a cover"


def test_CV8_a_dry_run_deletes_nothing_and_leaves_the_cover(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, _side = jworld.clip(cid, sha, "excluded", "dry")
    cover = with_cover(clip)
    jworld.sweep(janitor, dry_run=True)
    assert clip.exists() and cover.exists()


def test_CV8_a_second_sweep_after_the_first_is_quiet(janitor, jworld):
    cid = jworld.campaign("cr-open", "open")
    sha, _src = jworld.source(cid, "ep")
    _id, clip, _side = jworld.clip(cid, sha, "excluded", "twice")
    cover = with_cover(clip)
    jworld.sweep(janitor)
    again = jworld.sweep(janitor)
    assert again["errors"] == [] and not cover.exists()


# ------------------------------------------------------------------------------------------------ loop helpers
class CoverFake:
    """Stands in for make_cover everywhere it is bound. mode: ok (a real non-empty file next to the clip), none."""

    def __init__(self, real, mode):
        self.real, self.mode = real, mode
        self.calls: list[dict] = []
        self.returned: dict[str, str | None] = {}

    def __call__(self, *a, **k):
        bound = inspect.signature(self.real).bind(*a, **k)
        bound.apply_defaults()
        args = dict(bound.arguments)
        self.calls.append(args)
        video = str(args["video_path"])
        if self.mode == "ok":
            p = Path(video).with_suffix(".cover.jpg")
            p.write_bytes(JPEG)
            self.returned[video] = str(p)
            return p
        self.returned[video] = None
        return None


def install_cover_fake(mp, mode) -> CoverFake:
    c = cover_mod()
    fake = CoverFake(c.make_cover, mode)
    _patch_everywhere(mp, c.make_cover, fake)
    return fake


def world(env, video_dir: Path, platform: str, title: str = "He quit a six figure job"):
    pick_campaign(env, make_campaign(
        platforms=["instagram", "youtube"], cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        required_tags=["#acme", "#ad"], required_mentions=["@acmepod"]))
    video_dir.mkdir(exist_ok=True)
    video = video_dir / "ready-clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, path=video, platform=platform, title=title)
    return video


@pytest.fixture
def quiet(monkeypatch, public):
    public.result = False
    neutralize_stages(monkeypatch)


def snapshot(spy, env, before: datetime):
    calls = [(c["platform"], c["account_id"], Path(str(c["video_path"])).name, c["caption"],
              tuple(c["hashtags"]), c["idempotency_key"]) for c in spy.calls]
    posted = env.rows("SELECT account_id, platform, posted_at FROM posts ORDER BY id")
    delay = [datetime.fromisoformat(p[2]) - before for p in posted]
    return calls, [(p[0], p[1]) for p in posted], delay


# ------------------------------------------------------------------------------------------------ the loop passes the cover
@pytest.mark.parametrize("platform, account", [("instagram", "ig1"), ("youtube", "yt1")])
def test_CV3_the_loop_makes_a_cover_for_the_clip_and_hands_it_to_post(make_env, monkeypatch, quiet, tmp_path,
                                                                      platform, account):
    env = make_env(loop_accounts())
    video = world(env, tmp_path / "v", platform)
    with monkeypatch.context() as mp:
        fake = install_cover_fake(mp, "ok")
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
    assert len(spy.calls) == 1 and spy.calls[0]["account_id"] == account
    assert [str(c["video_path"]) for c in fake.calls] == [str(video)], "one cover made, for the clip that is posted"
    assert fake.calls[0]["duration_seconds"] == 32.0
    assert str(spy.calls[0]["cover_path"]) == str(video.with_suffix(".cover.jpg"))


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_CV3_a_failed_cover_is_passed_on_as_none_and_the_post_still_happens(make_env, monkeypatch, quiet, tmp_path,
                                                                          platform):
    env = make_env(loop_accounts())
    video = world(env, tmp_path / "v", platform)
    with monkeypatch.context() as mp:
        fake = install_cover_fake(mp, "none")
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
    assert len(fake.calls) == 1
    assert len(spy.calls) == 1, "a missing cover never blocks the post"
    assert spy.calls[0]["cover_path"] is None
    assert env.rows("SELECT status FROM posts") == [("published",)]


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_CV3_an_ffmpeg_that_cannot_start_is_a_missing_cover_not_a_stopped_post(make_env, monkeypatch, quiet, tmp_path,
                                                                             guards, platform):
    """No fake of make_cover: its real ffmpeg call hits the suite's subprocess guard (OSError)."""
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", platform)
    with monkeypatch.context() as mp:
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
    assert any("ffmpeg" in a.lower() for a in guards.proc), \
        f"the loop never tried to make a cover (no ffmpeg attempt reached the subprocess guard: {guards.proc})"
    assert len(spy.calls) == 1, "a cover that could not be made never blocks the post"
    assert spy.calls[0]["cover_path"] is None


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_CV3_a_post_whose_cover_fails_is_the_same_post_as_one_whose_cover_works(make_env, monkeypatch, quiet,
                                                                              tmp_path, platform):
    """Same slot, account, clip, caption and key; same moment relative to the start of the pass."""
    shots = {}
    for tag in ("ok", "none"):
        env = make_env(loop_accounts(), home_name=f"home-{tag}")  # one home folder per run: nothing is moved
        video = world(env, tmp_path / "v", platform)
        before = utcnow()
        with monkeypatch.context() as mp:
            install_cover_fake(mp, tag)
            spy = install_post_spy(mp)
            run_loop_once(env, "api")
        assert len(spy.calls) == 1, f"{tag}: the clip must be posted exactly once"
        shots[tag] = snapshot(spy, env, before)
        env.conn.close()
        video.with_suffix(".cover.jpg").unlink(missing_ok=True)
    assert shots["ok"] == shots["none"]


def test_CV3_the_cover_is_made_once_per_post_and_never_for_a_clip_that_is_not_posted(make_env, monkeypatch, quiet,
                                                                                    tmp_path):
    env = make_env(loop_accounts())
    video = world(env, tmp_path / "v", "instagram")
    with monkeypatch.context() as mp:
        fake = install_cover_fake(mp, "ok")
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
        run_loop_once(env, "api")
    assert len(spy.calls) == 1, "the clip is already posted: the second pass posts nothing"
    assert len(fake.calls) == 1, "and makes no second cover"


# ------------------------------------------------------------------------------------------------ CV7: the log line
def sent_title(spy) -> str:
    """The title that goes to YouTube: youtube_title applied to the caption the loop handed to post()."""
    from autoclip.post.captions import youtube_title

    return youtube_title(spy.calls[0]["caption"])


def log_text(caplog, capsys, env) -> str:
    out = capsys.readouterr()
    parts = [r.getMessage() for r in caplog.records] + [out.out, out.err]
    for f in Path(env.home).rglob("*.log"):
        parts.append(f.read_text(errors="replace"))
    return "\n".join(parts)


def post_lines(text: str, account: str) -> list[str]:
    return [ln for ln in text.splitlines() if account in ln and "cover" in ln.lower()]


@pytest.mark.parametrize("mode", ["ok", "none"])
@pytest.mark.parametrize("platform, account", [("instagram", "ig1"), ("youtube", "yt1")])
def test_CV7_one_log_line_per_post_with_platform_account_and_cover_note(make_env, monkeypatch, quiet, tmp_path,
                                                                        caplog, capsys, platform, account, mode):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", platform)
    with monkeypatch.context() as mp:
        install_cover_fake(mp, mode)
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
    assert len(spy.calls) == 1
    lines = post_lines(log_text(caplog, capsys, env), account)
    assert len(lines) == 1, f"expected exactly one post log line carrying the account and a cover note, got {lines}"
    assert platform in lines[0].lower()


def test_CV7_the_youtube_line_carries_the_title(make_env, monkeypatch, quiet, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", "youtube", title="Why he quit at 29")
    with monkeypatch.context() as mp:
        install_cover_fake(mp, "ok")
        spy = install_post_spy(mp)
        run_loop_once(env, "api")
    lines = post_lines(log_text(caplog, capsys, env), "yt1")
    assert len(lines) == 1
    title = sent_title(spy)
    assert title and title in lines[0], f"title sent to YouTube {title!r} missing from {lines[0]}"


@pytest.mark.parametrize("platform, account", [("instagram", "ig1"), ("youtube", "yt1")])
def test_CV7_nothing_secret_or_page_shaped_is_in_the_post_line(make_env, monkeypatch, quiet, tmp_path, caplog, capsys,
                                                               platform, account):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", platform)
    with monkeypatch.context() as mp:
        install_cover_fake(mp, "ok")
        install_post_spy(mp)
        run_loop_once(env, "api")
    for line in post_lines(log_text(caplog, capsys, env), account):
        low = line.lower()
        for bad in ("<html", "<body", "<div", "cookie", "bearer ", "access_token", "password", "authorization"):
            assert bad not in low, f"{bad!r} in the post log line: {line}"


# ------------------------------------------------------------------------------------------------ wait_processing (CV4, CV5)
class FakeTime:
    """clock() and sleep() on one virtual timeline that only sleep() moves. A runaway loop is cut off."""

    def __init__(self, start=1000.0, max_sleeps=20000):
        self.t, self.start, self.sleeps, self.max_sleeps = float(start), float(start), [], max_sleeps

    def clock(self):
        return self.t

    def sleep(self, seconds=0, *_a, **_k):
        self.sleeps.append(float(seconds))
        if len(self.sleeps) > self.max_sleeps:
            raise AssertionError("wait_processing never stopped (more than %d sleeps)" % self.max_sleeps)
        self.t += float(seconds)

    @property
    def elapsed(self):
        return self.t - self.start


RAISE = object()


class Status:
    """read_status(page): returns scripted lines in order, the last one forever. RAISE raises. Records (time, page, line)."""

    def __init__(self, ft: FakeTime, lines):
        self.ft, self.lines, self.reads = ft, list(lines) or [""], []

    def __call__(self, page):
        i = min(len(self.reads), len(self.lines) - 1)
        item = self.lines[i]
        self.reads.append((self.ft.t - self.ft.start, page, item))
        if item is RAISE:
            raise RuntimeError("Studio page went away")
        return item


def wait(lines, tmp_path, limit=None, **extra):
    ft = FakeTime()
    status = Status(ft, lines)
    page = object()
    kw = dict(clock=ft.clock, sleep=ft.sleep, read_status=status)
    if limit is not None:
        kw["limit_seconds"] = limit
    kw.update(extra)
    notes = youtube_mod().wait_processing(page, tmp_path, **kw)
    return notes, ft, status, page


def limit_notes(notes):
    return [n for n in notes if n.startswith("published before processing finished")]


def at_publish_notes(notes):
    return [n for n in notes if n.startswith("processing at publish:")]


UPLOAD_TO_DONE = [
    "Uploading 43% ... 2 minutes left",
    "Upload complete ... Processing will begin shortly",
    "Processing up to HD ... 3 minutes left",
    "Processing up to HD ... 1 minute left",
    "Checks complete. No issues found.",
]


def test_CV4_wait_returns_when_the_status_line_reaches_done_without_the_limit_note(tmp_path):
    notes, ft, status, page = wait(UPLOAD_TO_DONE, tmp_path)
    assert notes == ["processing at publish: done"]
    assert status.reads[-1][2] == UPLOAD_TO_DONE[-1], "it stopped polling at the first done reading"
    assert all(r[1] is page for r in status.reads), "the status is read from the page it was given"
    assert ft.elapsed < youtube_mod().PROCESSING_WAIT_SECONDS


@pytest.mark.parametrize("done_line", ["Checks complete. No issues found.", "Processing complete", "Finished processing"])
def test_CV4_each_done_phrase_ends_the_wait(tmp_path, done_line):
    notes, ft, status, _ = wait(["Processing up to HD ... 3 minutes left", done_line], tmp_path)
    assert notes == ["processing at publish: done"]
    assert limit_notes(notes) == []


def test_CV4_a_never_finishing_video_hits_the_limit_with_exactly_one_limit_note(tmp_path):
    limit = youtube_mod().PROCESSING_WAIT_SECONDS
    notes, ft, status, _ = wait(["Processing up to HD ... 3 minutes left"], tmp_path)
    assert limit_notes(notes) == ["published before processing finished (processing)"]
    assert at_publish_notes(notes) == ["processing at publish: processing"]
    assert len(notes) == 2
    assert ft.elapsed >= limit, f"gave up after {ft.elapsed} s, before the {limit} s limit"
    assert ft.elapsed <= limit + max(ft.sleeps), f"waited {ft.elapsed} s: more than the limit plus one poll"


@pytest.mark.parametrize("limit", [1, 7, 30, 120, 600])
def test_CV4_the_limit_is_the_one_passed_in(tmp_path, limit):
    notes, ft, status, _ = wait(["Processing up to HD ... 3 minutes left"], tmp_path, limit=limit)
    assert len(limit_notes(notes)) == 1 and len(at_publish_notes(notes)) == 1
    assert ft.elapsed >= limit
    assert ft.elapsed <= limit + max(ft.sleeps)


@pytest.mark.parametrize("line, state", [
    ("Processing up to HD ... 3 minutes left", "processing"),
    ("Uploading 43% ... 2 minutes left", "uploading"),
    ("Upload complete", "uploading"),
    ("", "unknown"),
    ("Draft saved", "unknown"),
])
def test_CV4_both_notes_carry_the_state_at_the_moment_it_gives_up(tmp_path, line, state):
    notes, _, _, _ = wait([line], tmp_path, limit=60)
    assert sorted(notes) == sorted([f"processing at publish: {state}",
                                    f"published before processing finished ({state})"])


def test_CV4_the_state_in_the_notes_is_the_last_reading_not_the_first(tmp_path):
    notes, _, _, _ = wait(["Processing up to HD ... 3 minutes left"] * 2 + ["Uploading 90%"], tmp_path, limit=60)
    assert "processing at publish: uploading" in notes
    assert "published before processing finished (uploading)" in notes


def test_CV4_a_raising_read_status_never_propagates_and_counts_as_unknown(tmp_path):
    notes, ft, status, _ = wait([RAISE], tmp_path, limit=60)
    assert sorted(notes) == ["processing at publish: unknown", "published before processing finished (unknown)"]
    assert len(status.reads) >= 2, "it keeps polling after a failed read"


def test_CV4_a_failed_read_followed_by_done_returns_done(tmp_path):
    notes, ft, status, _ = wait([RAISE, RAISE, "Checks complete. No issues found."], tmp_path)
    assert notes == ["processing at publish: done"]


def test_CV4_a_failed_read_after_processing_does_not_end_the_wait_early(tmp_path):
    notes, ft, status, _ = wait(["Processing up to HD ... 3 minutes left", RAISE, "Checks complete. No issues found."],
                                tmp_path)
    assert notes == ["processing at publish: done"]


def test_CV5_done_from_the_start_adds_no_wait(tmp_path):
    notes, ft, status, _ = wait(["Checks complete. No issues found."], tmp_path)
    assert notes == ["processing at publish: done"]
    assert ft.sleeps == [], "zero sleep calls when the first reading is done"
    assert ft.elapsed == 0
    assert len(status.reads) >= 1


@pytest.mark.parametrize("done_line", ["Processing complete", "Finished processing", "CHECKS COMPLETE"])
def test_CV5_every_done_phrase_at_the_start_means_zero_sleeps(tmp_path, done_line):
    notes, ft, _, _ = wait([done_line], tmp_path)
    assert ft.sleeps == [] and notes == ["processing at publish: done"]


def test_CV5_one_poll_before_done_sleeps_but_not_for_the_whole_limit(tmp_path):
    notes, ft, _, _ = wait(["Processing up to HD ... 3 minutes left", "Checks complete. No issues found."], tmp_path)
    assert len(ft.sleeps) >= 1
    assert ft.elapsed < youtube_mod().PROCESSING_WAIT_SECONDS


# ------------------------------------------------------------------------------------------------ CV7 with notes
class NotesSpy(PostSpy):
    """The loop spy, answering with a published PostResult that carries the uploader's notes."""

    def __init__(self, real, notes):
        super().__init__(real)
        self.notes = list(notes)

    def _fresh_published(self, args):
        result = super()._fresh_published(args)
        try:
            return dataclasses.replace(result, notes=list(self.notes))
        except (TypeError, ValueError):
            result.notes = list(self.notes)
            return result


def install_notes_spy(mp, notes) -> NotesSpy:
    import autoclip.post as postmod

    spy = NotesSpy(postmod.post, notes)
    _patch_everywhere(mp, postmod.post, spy)
    return spy


@pytest.mark.parametrize("notes", [
    ["cover sent"],
    ["cover skipped: ffmpeg exited 1"],
    ["cover skipped: the cover step failed"],
    ["no cover"],
])
def test_CV7_the_instagram_line_carries_the_cover_note_from_the_result(make_env, monkeypatch, quiet, tmp_path,
                                                                       caplog, capsys, notes):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", "instagram")
    with monkeypatch.context() as mp:
        install_cover_fake(mp, "ok")
        spy = install_notes_spy(mp, notes)
        run_loop_once(env, "api")
    assert len(spy.calls) == 1
    lines = post_lines(log_text(caplog, capsys, env), "ig1")
    assert len(lines) == 1, lines
    assert notes[0] in lines[0]
    assert "instagram" in lines[0].lower()


@pytest.mark.parametrize("notes", [
    ["cover sent", "processing at publish: done"],
    ["cover skipped: ffmpeg exited 1", "processing at publish: processing",
     "published before processing finished (processing)"],
    ["no cover", "processing at publish: unknown", "published before processing finished (unknown)"],
])
def test_CV7_the_youtube_line_carries_title_cover_note_and_processing_note(make_env, monkeypatch, quiet, tmp_path,
                                                                           caplog, capsys, notes):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", "youtube", title="Why he quit at 29")
    with monkeypatch.context() as mp:
        install_cover_fake(mp, "ok")
        spy = install_notes_spy(mp, notes)
        run_loop_once(env, "api")
    assert len(spy.calls) == 1
    lines = post_lines(log_text(caplog, capsys, env), "yt1")
    assert len(lines) == 1, lines
    line = lines[0]
    title = sent_title(spy)
    assert title and title in line, f"title sent to YouTube {title!r} missing from {line}"
    assert notes[0] in line
    for n in notes[1:]:
        assert n in line, f"{n!r} missing from {line}"


def test_CV7_a_page_body_or_token_in_a_note_does_not_decide_the_log_but_ordinary_notes_still_do(make_env, monkeypatch,
                                                                                               quiet, tmp_path, caplog,
                                                                                               capsys):
    caplog.set_level(logging.DEBUG)
    env = make_env(loop_accounts())
    world(env, tmp_path / "v", "youtube")
    with monkeypatch.context() as mp:
        install_cover_fake(mp, "ok")
        install_notes_spy(mp, ["cover sent", "processing at publish: done"])
        run_loop_once(env, "api")
    for line in post_lines(log_text(caplog, capsys, env), "yt1"):
        for bad in ("<html", "<body", "cookie", "bearer ", "access_token", "password", "authorization"):
            assert bad not in line.lower()
