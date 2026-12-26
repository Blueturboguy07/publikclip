"""RESTYLE and a camera change that do not end: what each clip of the session really is afterwards.
FILE-2 of docs/INVARIANTS.md, and two rules this file is written for:

STYLE-1 (as it was). Let v(t) be what a person sees who opens session j at time t: each clip's
  file, and the caption style the session says. A restyle, a camera change or a clip edit that is
  cancelled or fails: v(t1) = v(t0), or v(t1) is the finished new version of all clips. Never
  some of each.
STYLE-2 (it is what it says). After a run that ends well with captions c and camera m, each clip
  is what a new session with c and m gives, whatever was stopped before. So a step says "cached"
  only for files that are what its checkpoint says.

The clips are compared with those of a session that was never stopped. ffmpeg is a stand-in that
writes down what it was asked to burn in (the caption file, the camera's path), so a clip can be
asked what it is. It starts no other program, so it can never start itself."""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from publikclip_pipeline import cli, config
from publikclip_pipeline.jobs import queue

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")

HERE = Path(__file__).resolve().parent
CLIPS = [(0.0, 14.0), (20.0, 33.0), (40.0, 58.0), (60.0, 75.0)]
N = len(CLIPS)

FFMPEG = r"""#!{python} -SE
import json, os, re, sys, time
here, args = os.path.dirname(os.path.abspath(sys.argv[0])), sys.argv[1:]
if "-filters" in args:
    print(" .. subtitles         V->V       Render text subtitles onto input video")
    sys.exit(0)
if "h264_videotoolbox" in args and "null" in args:
    sys.exit(1)
def after(flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default
if after("-f") == "null" or args[-1] == "-":
    sys.exit(0)
graph = after("-filter_complex") or after("-vf") or ""
def text(pattern):
    m = re.search(pattern, graph)
    return open(m[1], encoding="utf-8").read() if m else None
out = args[-1]
captions = text(r"subtitles=filename='([^']+)'")
if out.endswith(".png"):
    open(out, "w").write(repr(captions))
    sys.exit(0)
trims = re.findall(r"\[0:v\]trim=start=([\d.]+):end=([\d.]+)", graph)
seconds = sum(float(b) - float(a) for a, b in trims) if trims else float(after("-t"))
with open(os.path.join(here, "writes"), "a") as f:
    f.write(out + "\n")
nth = len(open(os.path.join(here, "writes")).readlines())
plan = json.load(open(os.path.join(here, "stop.json")))
stop = plan["how"] if nth == plan.get("clip") else None
if stop == "short":  # a broken place in the video: ffmpeg ends there, and says all is well
    seconds /= 2
clip = json.dumps(dict(captions=captions, camera=text(r"sendcmd=f='([^']+)'"), start=after("-ss"), seconds=round(seconds, 3))) + "\nEND\n"
with open(out, "w", encoding="utf-8") as f:
    f.write(clip[: len(clip) // 2] if stop in ("hang", "die") else clip)
if stop == "hang":
    open(os.path.join(here, "reached"), "w").write(out)
    for _ in range(3000):
        time.sleep(0.1)
if stop in ("hang", "die"):
    sys.stderr.write("No space left on device\n")
    sys.exit(1)
"""

FFPROBE = r"""#!{python} -SE
import json, sys
try:
    clip, end = open(sys.argv[-1], encoding="utf-8").read().rsplit("\nEND", 1)
except (OSError, ValueError):
    sys.exit(1)
print(json.dumps(dict(format=dict(duration=str(json.loads(clip)["seconds"])),
    streams=[dict(codec_type="video", width=1080, height=1920), dict(codec_type="audio")])))
"""


class Studio:
    """One home with one session: ready to be directed and rendered, as after JUDGE."""

    def __init__(self, tmp: Path, captions: str, camera: str):
        self.tmp, self.home, self.tools, self.n = tmp, tmp / "home", tmp / "tools", 0
        self.tools.mkdir(parents=True)
        for name, body in (("ffmpeg", FFMPEG), ("ffprobe", FFPROBE)):
            (self.tools / name).write_text(body.replace("{python}", sys.executable))
            (self.tools / name).chmod(0o755)
        before = os.environ.get("PUBLIKCLIP_HOME")
        os.environ["PUBLIKCLIP_HOME"] = str(self.home)
        try:
            self._session(captions, camera)
        finally:
            os.environ.pop("PUBLIKCLIP_HOME") if before is None else os.environ.update(PUBLIKCLIP_HOME=before)
        self.ran_well(self.run("resume", self.id))

    def _session(self, captions: str, camera: str) -> None:
        movie = self.tmp / "talk.mp4"
        movie.write_bytes(b"a long talk")
        settings = config.Settings(caption_preset=captions)
        settings.camera.speaker_change = camera
        job = queue.create_job("file", str(movie), json.dumps(settings.to_json()))
        self.id, self.dir = job.id, job.dir
        with wave.open(str(job.dir / "audio16k.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\0\0" * 16000)
        grid = [1.0 + (i % 17) / 10 for i in range(800)]
        curves = job.dir / "curves.json"
        curves.write_text(json.dumps({"grid_sec": 0.1, "rms": grid, "dynamics": grid, "energy": grid, "flux": grid}))
        words = [{"word": f"word{i}", "start": i * 0.5, "end": i * 0.5 + 0.4, "score": 0.9, "speaker": (i // 6) % 2} for i in range(160)]
        talk = {"language": "en", "segments": [
            {"start": words[i]["start"], "end": words[i + 5]["end"], "text": "talk", "speaker": (i // 6) % 2, "words": words[i:i + 6]} for i in range(0, 156, 6)]}
        turns = [{"start": i * 3.0, "end": i * 3.0 + 3, "speaker": i % 2} for i in range(27)]
        data = {
            "ingest": {"title": "Talk", "media_path": str(movie), "audio_path": str(job.dir / "audio16k.wav"),
                       "probe": {"duration_sec": 80.0, "width": 1920, "height": 1080, "fps": 30.0}},
            "asr": talk, "diarize": {**talk, "turns": turns},
            "events": {"timeline": [], "curves_path": str(curves), "counts": {}}, "candidates": {"windows": []},
            "score": {"clips": [{"start": s, "end": e, "score": 80.0, "best_platform": "reels", "summary": "a clip", "music": None} for s, e in CLIPS]},
        }
        for stage in cli._stages():  # noqa: SLF001 - the app's own list of steps
            if stage.name in data:
                queue.write_checkpoint(job, stage.name, stage.schema_version, data[stage.name])

    # ---- what a person does ----
    def run(self, *args: str, stop: dict | None = None, politely: bool = False) -> int:
        """One command of the app. `stop`: {"clip": k, "how": "hang"|"die"|"short"}, {"look": k} or {"line": n}.
        A run that hangs is then cancelled, as the app does it (TERM, then KILL) or as Windows does it (KILL)."""
        self.n += 1
        stop = stop or {}
        for f in ("writes", "reached"):
            (self.tools / f).unlink(missing_ok=True)
        (self.tools / "stop.json").write_text(json.dumps(stop if "clip" in stop else {}))
        self.plan = self.tmp / f"plan{self.n}.json"
        self.plan.write_text(json.dumps({"args": args, **{k: stop[k] for k in ("look", "line") if k in stop}}))
        marks = (self.tools / "reached", Path(str(self.plan) + ".reached"))
        self.out = self.tmp / f"plan{self.n}.out"
        env = {k: v for k, v in os.environ.items() if not k.startswith("PUBLIKCLIP_")}
        with open(self.out, "wb") as out:
            proc = subprocess.Popen(
                [sys.executable, str(HERE / "restyle_worker.py"), str(self.plan)], stdout=out, stderr=out, start_new_session=True,
                env={**env, "PUBLIKCLIP_HOME": str(self.home), "PUBLIKCLIP_FFMPEG": str(self.tools / "ffmpeg")},
            )
        end = time.time() + 180
        self.cancelled = False
        try:
            while proc.poll() is None:
                if any(m.exists() for m in marks):
                    self.cancelled = True
                    if politely:
                        os.killpg(proc.pid, signal.SIGTERM)
                        time.sleep(0.5)
                    break
                assert time.time() < end, "the run never ended: " + self.says()
                time.sleep(0.01)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        return proc.returncode

    def restyle(self, captions: str, camera: str = "cut", **how) -> int:
        """RESTYLE ALL CLIPS: the page always sends both choices."""
        return self.run("resume", self.id, "--captions", captions, "--camera", camera, **how)

    def edit(self, clip: int, how: dict | None = None, **choice) -> int:
        """EDIT CLIP, a choice, RENDER THIS CLIP: the page saves the bounds each time."""
        start, end = CLIPS[clip]
        path = self.dir / "clip_edits.json"
        edits = json.loads(path.read_text()) if path.exists() else {}
        edits[str(clip)] = {"start": start, "end": end, "caption_preset": None, "camera_mode": None, **choice}
        path.write_text(json.dumps(edits))
        return self.run("edit", "render-clip", self.id, str(clip), stop=how)

    def says(self) -> str:
        return self.out.read_text()[-2500:]

    def ran_well(self, code: int) -> None:
        assert code == 0 and '"ok": true' in self.says(), self.says()

    def lines(self) -> int:
        return int(Path(str(self.plan) + ".lines").read_text())

    # ---- what a person sees ----
    def opened(self) -> dict:
        """Opening the session: what it says of itself, and what the file of each clip is."""
        def said(stage):
            try:
                return json.loads((self.dir / f"{stage}.json").read_text())["data"]
            except FileNotFoundError:
                return {}

        clips = {}
        for o in said("render").get("outputs", []):
            try:
                body, _end = Path(o["path"]).read_text().rsplit("\nEND", 1)
                clips[o["clip"]] = json.loads(body)
            except (OSError, ValueError) as err:
                clips[o["clip"]] = f"no whole file: {type(err).__name__}"
        return {"captions": said("render").get("caption_preset"), "clips": clips}

    def keep(self) -> Path:
        kept = self.tmp / f"kept{self.n}"
        shutil.copytree(self.home, kept)
        return kept

    def back_to(self, kept: Path) -> None:
        shutil.rmtree(self.home)
        shutil.copytree(kept, self.home)


class Truth:
    """What each clip is in a session that was made with this style and never stopped."""

    def __init__(self, tmp: Path):
        self.tmp, self.made = tmp, {}

    def studio(self, captions: str, camera: str) -> tuple[Studio, Path, dict]:
        if (captions, camera) not in self.made:
            s = Studio(self.tmp / f"{captions}-{camera}", captions, camera)
            seen = s.opened()
            assert (seen["captions"], len(seen["clips"])) == (captions, N)
            self.made[captions, camera] = (s, s.keep(), seen)
        return self.made[captions, camera]

    def of(self, captions: str, camera: str = "cut") -> dict:
        return self.studio(captions, camera)[2]

    def edited(self, captions: str, camera: str, clip: int, **choice) -> dict:
        key = (captions, camera, clip, json.dumps(choice))
        if key not in self.made:
            s, kept, _seen = self.studio(captions, camera)
            s.ran_well(s.edit(clip, **choice))
            self.made[key] = s.opened()["clips"][clip]
            s.back_to(kept)
        return self.made[key]


@pytest.fixture(scope="module")
def truth(tmp_path_factory):
    return Truth(tmp_path_factory.mktemp("truth"))


@pytest.fixture
def studio(tmp_path):
    """A finished session: classic captions, hard cuts."""
    return Studio(tmp_path / "s", "classic", "cut")


def name(truth: Truth, clip) -> str:
    """For the failure text: which style this clip has."""
    for key, made in truth.made.items():
        if len(key) == 2 and clip in made[2]["clips"].values():
            return "+".join(key)
    return clip if isinstance(clip, str) else "another style"


def differs(truth: Truth, seen: dict, want: dict) -> str:
    def words(v):
        return f"it says {v['captions']}, the clips are {[name(truth, c) for c in v['clips'].values()]}"

    return f"{words(seen)}\nwanted: {words(want)}"


def test_the_stand_ins_tell_the_styles_apart(truth):
    """This file's own tools: each caption style, and a hard cut against a pan, is seen in every clip."""
    seen = [truth.of(*s)["clips"] for s in (("classic", "cut"), ("beast", "cut"), ("minimal", "cut"), ("classic", "pan"))]
    for i in range(N):
        assert len({json.dumps(c[i]) for c in seen}) == 4, i


def same(truth: Truth, seen: dict, want: dict, note: object = "") -> None:
    if seen != want:
        pytest.fail(f"{note} {differs(truth, seen, want)}", pytrace=False)


@pytest.mark.parametrize("politely", [False, True], ids=["killed", "asked first"])
@pytest.mark.parametrize("done", [0, 1, 2, N - 1])
def test_style_1_a_cancelled_restyle_leaves_the_session_as_it_was(studio, truth, done, politely):
    before = studio.opened()
    assert before == truth.of("classic")
    studio.restyle("beast", stop={"clip": done + 1, "how": "hang"}, politely=politely)
    assert studio.cancelled, studio.says()
    after = studio.opened()
    same(truth, after, before, f"cancelled after {done} clips.")


CAMERA_STOPS = [{"look": 1}, {"look": 2}, {"look": N}, {"clip": 1, "how": "hang"}, {"clip": 3, "how": "hang"}]
WHERE = ["DIRECT 0 done", "DIRECT 1 done", "DIRECT all but 1 done", "RENDER 0 done", "RENDER 2 done"]


@pytest.mark.parametrize("captions", ["classic", "beast"])
@pytest.mark.parametrize("stop", CAMERA_STOPS, ids=WHERE)
def test_style_1_a_cancelled_camera_change_leaves_the_session_as_it_was(studio, truth, stop, captions):
    before = studio.opened()
    studio.restyle(captions, "pan", stop=stop)
    assert studio.cancelled, "the camera change never got to this place: " + studio.says()
    after = studio.opened()
    same(truth, after, before)


@pytest.mark.parametrize("target", [("classic", "cut"), ("beast", "cut"), ("minimal", "cut")], ids=["the old style", "the cancelled style", "a third style"])
@pytest.mark.parametrize("done", [0, 1, 2, N - 1])
def test_style_2_after_a_cancelled_restyle_every_clip_gets_the_style_that_was_asked(studio, truth, done, target):
    studio.restyle("beast", stop={"clip": done + 1, "how": "hang"})
    assert studio.cancelled
    studio.ran_well(studio.restyle(*target))
    seen = studio.opened()
    same(truth, seen, truth.of(*target), f"cancelled after {done} clips.")


@pytest.mark.parametrize("target", [("classic", "cut"), ("classic", "pan"), ("beast", "cut")], ids=["the old camera", "the cancelled camera", "the old camera, new captions"])
@pytest.mark.parametrize("stop", CAMERA_STOPS, ids=WHERE)
def test_style_2_after_a_cancelled_camera_change_every_clip_gets_the_camera_that_was_asked(studio, truth, stop, target):
    studio.restyle("classic", "pan", stop=stop)
    # a camera change that never comes to RENDER is the fault of the test below, not of this one
    cancelled = studio.cancelled
    studio.ran_well(studio.restyle(*target))
    seen = studio.opened()
    same(truth, seen, truth.of(*target), f"cancelled: {cancelled}.")


def test_style_2_a_camera_change_with_the_same_captions_changes_the_clips(studio, truth):
    """No stop at all: the person only presses `pan`, and later `cut` again."""
    for camera in ("pan", "cut"):
        studio.ran_well(studio.restyle("classic", camera))
        seen = studio.opened()
        same(truth, seen, truth.of("classic", camera))


def test_style_2_a_restyle_that_was_done_before_is_done_at_once(studio, truth):
    """Guard: the way back must not be bought with rendering everything each time."""
    studio.ran_well(studio.restyle("classic"))
    assert not (studio.tools / "writes").exists(), "the clips were right, and all were rendered again"
    assert studio.opened() == truth.of("classic")


@pytest.mark.parametrize("stop, asked", [
    ({"clip": 2, "how": "hang"}, ("beast", "cut")),
    ({"look": 4}, ("classic", "pan")),
    ({"clip": 2, "how": "hang"}, ("beast", "pan")),
], ids=["restyle", "camera change", "both"])
@pytest.mark.parametrize("choice", [{}, {"start": 41.0, "end": 55.0}, {"caption_preset": "minimal"}], ids=["no change", "new bounds", "own captions"])
def test_style_2_a_clip_edit_after_a_cancelled_restyle_fits_the_session(studio, truth, stop, asked, choice):
    before = studio.opened()
    studio.restyle(*asked, stop=stop)
    assert studio.cancelled
    studio.ran_well(studio.edit(2, **choice))
    seen = studio.opened()
    want = {**before, "clips": {**before["clips"], 2: truth.edited("classic", "cut", 2, **choice)}}
    same(truth, seen, want)


@pytest.mark.parametrize("style", [("beast", "cut"), ("classic", "pan"), ("beast", "pan")], ids="+".join)
def test_style_2_a_clip_edit_after_a_finished_restyle_fits_the_session(studio, truth, style):
    """The clip editor shows the session's style as chosen, so a clip with no choice of its own keeps it."""
    studio.ran_well(studio.restyle(*style))
    studio.ran_well(studio.edit(2, start=41.0, end=55.0))
    got, want = studio.opened()["clips"][2], truth.edited(*style, 2, start=41.0, end=55.0)
    assert got["captions"] == want["captions"], "the captions are not the session's"
    assert got["camera"] == want["camera"], "the camera is not the session's"


@pytest.mark.parametrize("work", ["restyle", "camera", "edit"])
@pytest.mark.parametrize("how", ["die", "short"], ids=["ffmpeg fails", "ffmpeg ends too early and says all is well"])
def test_file_2_style_1_a_render_that_fails_halfway_leaves_the_finished_clips_whole(studio, truth, how, work):
    before = studio.opened()
    if work == "edit":
        code = studio.edit(2, how={"clip": 1, "how": how}, caption_preset="beast")
    else:
        code = studio.restyle(*(("beast", "cut") if work == "restyle" else ("beast", "pan")), stop={"clip": 3, "how": how})
    said = studio.says()
    after = studio.opened()
    whole = [c["seconds"] for c in after["clips"].values() if isinstance(c, dict)]
    assert whole == [e - s for s, e in CLIPS], f"a finished clip is not whole any more: {whole}"
    same(truth, after, before)
    assert code != 0 and '"ok": false' in said, "and the person is told: " + said


@pytest.mark.parametrize("asked", [("beast", "cut"), ("beast", "pan")], ids="+".join)
def test_style_2_try_again_after_a_failed_restyle_ends_that_restyle(studio, truth, asked):
    """TRY AGAIN continues the session with no style of its own (App.tsx, retry)."""
    assert studio.restyle(*asked, stop={"clip": 3, "how": "die"}) != 0
    studio.ran_well(studio.run("resume", studio.id))
    seen = studio.opened()
    same(truth, seen, truth.of(*asked))


STYLES = [(c, m) for c in ("classic", "beast", "minimal") for m in ("cut", "pan")]


def moment(dice: random.Random, lines: int) -> dict:
    """Generated stops: in a clip, in DIRECT, a full disk, between two lines of the code."""
    kind = dice.choice(["clip", "clip", "look", "line", "line", "die"])
    if kind == "line":
        # the last lines are the ones where files and checkpoints get their final names
        return {"line": dice.randint(1, lines) if dice.random() < 0.6 else dice.randint(int(lines * 0.97), lines)}
    k = dice.randint(1, N)
    return {"look": k} if kind == "look" else {"clip": k, "how": "die" if kind == "die" else "hang"}


def lines_of_a_restyle(studio: Studio) -> int:
    kept = studio.keep()
    studio.ran_well(studio.restyle("beast", "pan", stop={"line": 10**9}))
    n = studio.lines()
    studio.back_to(kept)
    return n


@pytest.mark.parametrize("seed", [11, 12, 13, 14])
def test_style_1_generated_stops_never_leave_a_mix(studio, truth, seed):
    """A person who restyles, cancels, edits a clip and restyles again, in any order."""
    dice = random.Random(seed)
    lines = lines_of_a_restyle(studio)
    diary, edited = [], set()
    for _ in range(7):
        before = studio.opened()
        style = dice.choice(STYLES)
        act = dice.choice(["cancel", "cancel", "cancel", "restyle", "edit"])
        if act == "edit":
            clip, choice = dice.randrange(N), dice.choice([{}, {"caption_preset": "hormozi"}])
            diary.append(f"edit clip {clip} {choice}")
            studio.ran_well(studio.edit(clip, **choice))
            seen = studio.opened()
            others = {i: c for i, c in seen["clips"].items() if i != clip}
            assert others == {i: c for i, c in before["clips"].items() if i != clip}, diary
            edited.add(clip)
            continue
        stop = moment(dice, lines) if act == "cancel" else None
        diary.append(f"{act} {'+'.join(style)} {stop or ''}")
        code = studio.restyle(*style, stop=stop, politely=dice.random() < 0.5)
        seen = studio.opened()
        if code == 0:
            # nothing to do for a style the session has already: then an edited clip stays as it is
            stays = edited if seen == before else set()
            same(truth, {**seen, "clips": {**seen["clips"], **{i: truth.of(*style)["clips"][i] for i in stays}}}, truth.of(*style), diary)
            edited = set(stays)
        elif seen != truth.of(*style):
            same(truth, seen, before, diary)
        else:
            edited = set()


@pytest.mark.parametrize("seed", [21, 22, 23, 24, 25, 26])
def test_style_2_generated_stops_never_make_a_later_run_say_cached_for_other_files(studio, truth, seed):
    """However often it was stopped: the run that ends well gives the style it was asked for."""
    dice = random.Random(seed)
    lines = lines_of_a_restyle(studio)
    diary = []
    for _ in range(3):
        for _ in range(dice.randint(1, 3)):
            style, stop = dice.choice(STYLES), moment(dice, lines)
            diary.append(f"cancel {'+'.join(style)} {stop}")
            studio.restyle(*style, stop=stop)
        seen = studio.opened()
        # often the style the session says it has: that is the one a step may take for done
        style = dice.choice(STYLES)
        if dice.random() < 0.7 and seen["captions"]:
            style = (seen["captions"], style[1])
        diary.append(f"restyle {'+'.join(style)}")
        studio.ran_well(studio.restyle(*style))
        seen = studio.opened()
        same(truth, seen, truth.of(*style), diary)
