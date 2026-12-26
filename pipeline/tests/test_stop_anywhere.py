"""FILE-1, FILE-2, STOP-5 and STOP-7 of docs/INVARIANTS.md: the real pipeline work in a process of
its own, stopped as CANCEL, a power cut or a full disk stops it, at generated moments (fixed seeds).

ffmpeg is the real one behind a small front: it writes its file up to a generated share and then
hangs (the whole process group is killed there) or dies (a full disk)."""

from __future__ import annotations

import csv
import hashlib
import http.server
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
import zipfile
from pathlib import Path

import numpy as np
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.render import ffmpeg_bin

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="process groups and file size limits are POSIX")

HERE = Path(__file__).resolve().parent
NEVER = 10**9

FRONT = """#!{python}
import json, os, subprocess, sys, tempfile, time
here = os.path.dirname(os.path.abspath(sys.argv[0]))
real, args = {real!r}, sys.argv[1:]
out = args[-1] if args else "-"
if out.startswith("-") or out.startswith("pipe:") or not os.path.splitext(out)[1]:
    os.execv(real, [real] + args)
if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
    os.execv(real, [real] + args)
hold = tempfile.mkdtemp(dir=here)
whole = os.path.join(hold, "whole" + os.path.splitext(out.removesuffix(".part"))[1])
code = subprocess.call([real] + args[:-1] + ["-y", whole])
if code:
    sys.exit(code)
plan = json.load(open(os.path.join(here, "stop.json")))
with open(os.path.join(here, "writes"), "a") as f:
    f.write(out + "\\n")
nth = len(open(os.path.join(here, "writes")).readlines())
data = open(whole, "rb").read()
stop = nth == plan.get("nth")
with open(out, "wb") as f:
    f.write(data[: int(len(data) * plan["share"])] if stop else data)
if stop:
    open(os.path.join(here, "reached"), "w").write(out)
    if plan["how"] == "die":
        sys.stderr.write("No space left on device\\n")
        sys.exit(1)
    while True:
        time.sleep(1)
"""


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A home, a front for ffmpeg, and a way to run and stop work."""
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    ffmpeg_bin.resolve.cache_clear()
    real = shutil.which(ffmpeg_bin.ffmpeg())
    if not real:
        pytest.skip("no ffmpeg on this machine")
    probe = shutil.which(ffmpeg_bin.ffprobe())
    front = tmp_path / "front"
    front.mkdir()
    (front / "ffmpeg").write_text(FRONT.format(python=sys.executable, real=real))
    (front / "ffmpeg").chmod(0o755)
    (front / "ffprobe").symlink_to(probe)
    desk = Desk(tmp_path, front, real)
    yield desk
    ffmpeg_bin.resolve.cache_clear()


class Desk:
    def __init__(self, tmp: Path, front: Path, real: str):
        self.tmp, self.front, self.real, self.n = tmp, front, real, 0
        self.home = tmp / "home"

    def job(self, source: Path) -> queue.Job:
        return queue.create_job("file", str(source), json.dumps(config.Settings().to_json()))

    def work(self, stop: dict | None = None, *, env: dict | None = None, **plan) -> int:
        """Runs one piece of work. `stop` is {nth, share, how} for ffmpeg, or {line}, or {bytes}."""
        self.n += 1
        stop = stop or {}
        for f in ("writes", "reached"):
            (self.front / f).unlink(missing_ok=True)
        (self.front / "stop.json").write_text(json.dumps(stop if "nth" in stop else {}))
        self.plan = self.tmp / f"plan{self.n}.json"
        self.plan.write_text(json.dumps({**plan, "home": str(self.home), **{k: stop[k] for k in ("line", "bytes") if k in stop}}))
        self.out = self.tmp / f"plan{self.n}.out"
        with open(self.out, "wb") as out:
            proc = subprocess.Popen(
                [sys.executable, str(HERE / "stop_worker.py"), str(self.plan)],
                env={**os.environ, "PUBLIKCLIP_FFMPEG": str(self.front / "ffmpeg"), **(env or {})},
                stdout=out, stderr=out, start_new_session=True,
            )
        end = time.time() + 240
        try:
            while proc.poll() is None:
                if stop.get("how") == "hang" and (self.front / "reached").exists():
                    break
                assert time.time() < end, "the work never ended: " + self.out.read_text()[-2000:]
                time.sleep(0.01)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        return proc.returncode

    def lines(self) -> int:
        return int(Path(str(self.plan) + ".lines").read_text())

    def says(self) -> str:
        return self.out.read_text()[-3000:]

    # ---- is it whole? ----
    def length(self, path: Path) -> float:
        """Decodes every frame; a torn file fails. Returns the seconds of picture or sound."""
        r = subprocess.run(
            [self.real, "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True
        )
        assert r.returncode == 0 and not r.stderr.strip(), f"{path.name} is torn: {r.stderr[-300:]}"
        r = subprocess.run(
            [str(self.front / "ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True,
        )
        return float(r.stdout)

    def wav(self, path: Path, rate: int, seconds: float) -> None:
        with wave.open(str(path)) as w:
            assert w.getframerate() == rate
            frames = w.getnframes()
            assert len(w.readframes(frames)) == frames * w.getsampwidth() * w.getnchannels(), f"{path.name} is torn"
        assert abs(frames / rate - seconds) < 0.3, f"{path.name}: {frames / rate:.2f} s of {seconds} s"


def _video(real: str, dst: Path, seconds: int, *, uneven: bool) -> Path:
    vf = ["-vf", "select='if(lt(mod(t,2),1),1,not(mod(n,3)))'", "-fps_mode", "vfr"] if uneven else []
    subprocess.run(
        [real, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=30:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=300:duration={seconds}", *vf,
         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(dst)],
        check=True,
    )
    return dst


def _stops(dice: random.Random, writes: int, lines: int, n: int):
    """Generated moments: in the middle of a file, a full disk, between two lines of the code."""
    for _ in range(n):
        kind = dice.choice(["hang", "hang", "die", "line", "line"])
        if kind == "line":
            yield {"line": dice.randint(1, lines)}
        else:
            yield {"nth": dice.randint(1, writes), "share": dice.choice([0.0, 0.3, 0.9, 1.0, dice.random()]), "how": kind}


# --- FILE-1 ---------------------------------------------------------------------------------


def test_file_1_ingest_leaves_no_half_video_or_sound(desk):
    dice = random.Random(11)
    source = _video(desk.real, desk.tmp / "phone clip.mp4", 6, uneven=True)

    def check(job, complete=False):
        cfr, wav = job.dir / "media_cfr.mp4", job.dir / "audio16k.wav"
        if complete:
            assert cfr.exists() and wav.exists()
        if cfr.exists():
            assert abs(desk.length(cfr) - 6) < 0.4
        if wav.exists():
            desk.wav(wav, 16000, 6)

    job = desk.job(source)
    assert desk.work({"line": NEVER}, work="ingest", job=job.id) == 0, desk.says()
    lines = desk.lines()
    writes = len((desk.front / "writes").read_text().splitlines())
    assert writes == 2, "a phone video needs a steady copy and a sound file"
    check(job, complete=True)
    for stop in _stops(dice, writes, lines, 16):
        job = desk.job(source)
        assert desk.work(stop, work="ingest", job=job.id) != 0, stop
        check(job)
        assert desk.work(work="ingest", job=job.id) == 0, (stop, desk.says())
        check(job, complete=True)


def _speech(path: Path, seconds: float, rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.random.default_rng(3).normal(size=int(rate * seconds)) * 3000).astype("<i2").tobytes())


def _words(seconds: float) -> dict:
    words = [{"word": f"word{i}", "start": i * 0.5, "end": i * 0.5 + 0.4, "score": 0.9, "speaker": "S0"} for i in range(int(seconds * 2))]
    segments = [
        {"start": words[i]["start"], "end": words[min(i + 7, len(words) - 1)]["end"], "text": "talk", "speaker": "S0", "words": words[i : i + 8]}
        for i in range(0, len(words), 8)
    ]
    return {"language": "en", "segments": segments}


def test_file_1_listen_leaves_no_half_sound(desk):
    dice = random.Random(12)
    source = _video(desk.real, desk.tmp / "talk.mp4", 5, uneven=False)

    def fresh():
        job = desk.job(source)
        _speech(job.dir / "audio16k.wav", 5)
        return job, {"ingest": {"media_path": str(source), "audio_path": str(job.dir / "audio16k.wav"), "probe": {"duration_sec": 5}}, "asr": _words(5)}

    job, prior = fresh()
    assert desk.work({"line": NEVER}, work="events", job=job.id, prior=prior) == 0, desk.says()
    lines = desk.lines()
    desk.wav(job.dir / "audio32k.wav", 32000, 5)
    for stop in _stops(dice, 1, lines, 8):
        job, prior = fresh()
        desk.work(stop, work="events", job=job.id, prior=prior)
        if (job.dir / "audio32k.wav").exists():
            desk.wav(job.dir / "audio32k.wav", 32000, 5)
        assert desk.work(work="events", job=job.id, prior=prior) == 0, desk.says()
        desk.wav(job.dir / "audio32k.wav", 32000, 5)


def test_file_1_speakers_leaves_no_half_voice_file(desk):
    dice = random.Random(13)

    def fresh():
        job = desk.job(desk.tmp / "x.mp4")
        _speech(job.dir / "audio16k.wav", 120)
        return job, {"ingest": {"media_path": "x", "audio_path": str(job.dir / "audio16k.wav"), "probe": {"duration_sec": 120}}, "asr": _words(120)}

    job, prior = fresh()
    assert desk.work({"line": NEVER}, work="diarize", job=job.id, prior=prior) == 0, desk.says()
    lines = desk.lines()
    whole = np.load(job.dir / "diar_embeddings.npy")
    size = (job.dir / "diar_embeddings.npy").stat().st_size
    assert size > 60_000
    stops = [{"bytes": dice.randint(40_000, size - 1)} for _ in range(5)] + [{"line": dice.randint(1, lines)} for _ in range(4)]
    for stop in stops:
        job, prior = fresh()
        assert desk.work(stop, work="diarize", job=job.id, prior=prior) != 0, stop
        npy = job.dir / "diar_embeddings.npy"
        if npy.exists():
            assert np.array_equal(np.load(npy), whole)
        assert desk.work(work="diarize", job=job.id, prior=prior) == 0, desk.says()
        assert np.array_equal(np.load(npy), whole)


TOOL = b"#!/bin/sh\necho ' .. subtitles         V->V       Render text subtitles'\n#" + b"x" * 400_000 + b"\n"
mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="the static ffmpeg of the Mac")


class ToolServer:
    """The site with ffmpeg.zip and ffprobe.zip. `cut[name]`: that share of the file, then the
    line closes; `silent`: these names get half a file and then nothing more."""

    def __init__(self, dice: random.Random):
        self.packed, self.cut, self.silent, self.asked = {}, {}, set(), []
        for name in ("ffmpeg", "ffprobe"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(name, TOOL + name.encode())
                z.writestr("LICENSE", dice.randbytes(60_000))  # so that the zip itself has some size
            self.packed[name] = buf.getvalue()
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                name = Path(self.path).stem
                site.asked.append(name)
                body = site.packed[name]
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                share = 0.5 if name in site.silent else site.cut.pop(name, 1.0)
                self.wfile.write(body[: int(share * len(body))])
                while name in site.silent:
                    time.sleep(0.05)

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.plan = dict(
            work="tools", job="", server=f"http://127.0.0.1:{self.server.server_port}",
            env={"PUBLIKCLIP_FFMPEG": "", "PATH": "/usr/bin:/bin", "NO_PROXY": "127.0.0.1"},
        )


@pytest.fixture
def site():
    site = ToolServer(random.Random(14))
    yield site
    site.silent.clear()
    site.server.shutdown()


@mac_only
def test_file_1_a_stopped_tool_download_leaves_no_half_tool(desk, site):
    """ffmpeg and ffprobe on a fresh Mac. The line may die in the zip; the stop may hit the unpacking."""
    dice = random.Random(14)

    def check():
        found = 0
        for name in ("ffmpeg", "ffprobe"):
            f = desk.home / "bin" / name
            if f.exists():
                found += 1
                assert f.read_bytes() == TOOL + name.encode(), f"{name} is half a tool"
                assert os.access(f, os.X_OK), f"{name} cannot run"
        return found

    assert desk.work({"line": NEVER}, **site.plan) == 0, desk.says()
    assert check() == 2
    lines = desk.lines()
    for i in range(20):
        shutil.rmtree(desk.home / "bin")
        how = dice.choice(["zip", "unpack", "line", "line"])
        stop = {"line": dice.randint(1, lines)} if how == "line" else {}
        if how == "zip":
            site.cut[dice.choice(["ffmpeg", "ffprobe"])] = dice.random()
        if how == "unpack":
            stop = {"bytes": dice.randint(len(site.packed["ffmpeg"]) + 1, len(TOOL))}
        desk.work(stop, **site.plan)
        check()
        site.cut.clear()
        assert desk.work(**site.plan) == 0, (i, how, desk.says())
        assert check() >= 1


@mac_only
def test_the_run_after_a_stop_between_the_two_tools_has_both(desk, site):
    """A fresh Mac, CANCEL while ffprobe comes down: ffmpeg is there, ffprobe is not. The next run
    needs ffprobe to read the video."""
    site.silent.add("ffprobe")
    stopper = threading.Thread(target=desk.work, kwargs={"stop": {"how": "hang"}, **site.plan})
    stopper.start()
    end = time.time() + 60
    while "ffprobe" not in site.asked:
        assert time.time() < end
        time.sleep(0.01)
    (desk.front / "reached").touch()  # the person presses CANCEL
    stopper.join(60)
    assert (desk.home / "bin/ffmpeg").exists() and not (desk.home / "bin/ffprobe").exists()
    site.silent.clear()
    desk.work(**site.plan)
    assert (desk.home / "bin/ffprobe").exists(), "the next run took ffmpeg alone for finished and never asks for ffprobe"


@pytest.mark.parametrize("pinned", [True, False])
def test_a_model_download_stopped_at_any_moment_goes_on_and_ends_whole(desk, pinned):
    """Also in the last moment: every byte is here, the file has not got its name yet. A server
    answers 416 to a person who asks for the bytes after the last one."""
    dice = random.Random(16)
    body = dice.randbytes(1_500_000)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            first = int((re.match(r"bytes=(\d+)-", self.headers.get("range", "")) or [0, 0])[1])
            code = 416 if first >= len(body) else 206 if first else 200
            rest = b"" if code == 416 else body[first:]
            self.send_response(code)
            self.send_header("content-length", str(len(rest)))
            if code == 206:
                self.send_header("content-range", f"bytes {first}-{len(body) - 1}/{len(body)}")
            self.end_headers()
            try:
                self.wfile.write(rest)
            except OSError:
                pass

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    plan = dict(work="model", job="", server=f"http://127.0.0.1:{server.server_port}/w.bin", env={"NO_PROXY": "127.0.0.1"},
                sha256=hashlib.sha256(body).hexdigest() if pinned else None)
    dest = desk.home / "models" / "m" / "w.bin"
    try:
        assert desk.work({"line": NEVER}, **plan) == 0, desk.says()
        assert dest.read_bytes() == body
        lines = desk.lines()
        moments = [("line", dice.randint(1, lines)) for _ in range(6)] + [("bytes", dice.randint(1, len(body) - 1)) for _ in range(4)]
        moments += [("all bytes", None)]
        for how, n in moments:
            shutil.rmtree(dest.parent)
            if how == "all bytes":  # the stop between the last byte and the final name
                desk.work({"bytes": len(body) - 1}, **plan)
                [part] = dest.parent.iterdir()
                part.write_bytes(body)
            else:
                desk.work({how: n}, **plan)
            assert not dest.exists() or dest.read_bytes() == body, f"{how} {n}: half a model"
            code = desk.work(**plan)
            assert code == 0 and dest.read_bytes() == body, f"stopped at {how} {n}: the next try fails: {desk.says()[-300:]}"
    finally:
        server.shutdown()


# --- clips: FILE-1 for the first render, FILE-2 for a restyle and an edit ---------------------


CLIPS = [(0.0, 2.0), (2.5, 4.5), (5.0, 7.5)]


def _ready_to_render(desk) -> tuple[queue.Job, dict]:
    source = desk.tmp / "talk.mp4"
    if not source.exists():
        _video(desk.real, source, 9, uneven=False)
    job = desk.job(source)
    grid = np.arange(0, 9, 0.1)
    flat = [1.0] * len(grid)
    (job.dir / "curves.json").write_text(json.dumps({"grid_sec": 0.1, "rms": flat, "dynamics": flat, "energy": flat, "flux": flat}))

    def trajectory(i, start, end):
        n = int(round((end - start) * 30))
        path = job.dir / f"trajectory_{i}.json"
        path.write_text(json.dumps({"fps": 30, "frames": [[80.0, 0.0, 135.0, 240.0]] * n, "cuts": [], "punches": []}))
        return str(path)

    prior = {
        "ingest": {"title": "Talk", "media_path": str(source), "audio_path": str(job.dir / "audio16k.wav"),
                   "probe": {"duration_sec": 9.0, "width": 320, "height": 240, "fps": 30.0}},
        "asr": _words(9), "diarize": {**_words(9), "turns": []},
        "events": {"timeline": [], "curves_path": str(job.dir / "curves.json"), "counts": {}},
        "score": {"clips": [{"start": s, "end": e, "score": 80.0, "best_platform": "reels", "summary": "a clip", "music": None} for s, e in CLIPS]},
        "camera": {"trajectories": {str(i): trajectory(i, s, e) for i, (s, e) in enumerate(CLIPS)}},
    }
    _speech(job.dir / "audio16k.wav", 9)
    for stage, data in prior.items():
        version = 1
        queue.write_checkpoint(job, stage, version, data)
    return job, prior


def _clips(job) -> dict[str, Path]:
    return {p.name: p for p in sorted((job.dir / "clips").glob("clip_*.mp4")) if re.fullmatch(r"clip_\d+\.mp4", p.name)}


def _playable(desk, job, seconds=None) -> None:
    for i, path in enumerate(_clips(job).values()):
        want = (seconds or [e - s for s, e in CLIPS])[i]
        want = want if isinstance(want, (list, tuple)) else [want]
        got = desk.length(path)
        assert any(abs(got - w) < 0.4 for w in want), f"{path.name}: {got} s, not one of {want}"


def test_file_1_a_stopped_first_render_leaves_no_half_clip(desk):
    dice = random.Random(15)
    job, prior = _ready_to_render(desk)
    assert desk.work({"line": NEVER}, work="render", job=job.id, prior=prior) == 0, desk.says()
    lines = desk.lines()
    writes = len((desk.front / "writes").read_text().splitlines())
    assert len(_clips(job)) == 3 and writes >= 3
    _playable(desk, job)
    for stop in _stops(dice, writes, lines, 8):
        job, prior = _ready_to_render(desk)
        desk.work(stop, work="render", job=job.id, prior=prior)
        _playable(desk, job)
        assert desk.work(work="render", job=job.id, prior=prior) == 0, desk.says()
        assert len(_clips(job)) == 3
        _playable(desk, job)


def test_file_2_a_stopped_restyle_or_edit_keeps_every_finished_clip(desk):
    dice = random.Random(22)
    job, prior = _ready_to_render(desk)
    assert desk.work(work="render", job=job.id, prior=prior) == 0, desk.says()
    first = desk.tmp / "first"
    shutil.copytree(job.dir, first)

    def edited(clip):
        start, end = CLIPS[clip]
        (job.dir / "clip_edits.json").write_text(json.dumps({str(clip): {"start": start, "end": end - 1.0, "caption_preset": "beast"}}))

    index = 1
    counts = {}
    for kind in ("restyle", "edit"):
        plan = dict(work="render", prior=prior, settings={"caption_preset": "beast"}) if kind == "restyle" else dict(work="edit", clip=index)
        edited(index)
        assert desk.work({"line": NEVER}, job=job.id, **plan) == 0, desk.says()
        writes = (desk.front / "writes").read_text().splitlines()
        counts[kind] = (plan, len(writes), desk.lines())
        assert writes, kind
    for i in range(16):
        shutil.rmtree(job.dir)
        shutil.copytree(first, job.dir)
        kind = ("restyle", "edit")[i % 2]
        plan, writes, lines = counts[kind]
        edited(index)
        before = _clips(job)
        assert len(before) == 3
        [stop] = _stops(dice, writes, lines, 1)
        desk.work(stop, job=job.id, **plan)
        assert _clips(job) == before, f"{kind} {stop}: a finished clip is gone"
        full = [e - s for s, e in CLIPS]
        full[index] = (full[index], full[index] - 1.0) if kind == "edit" else full[index]
        _playable(desk, job, full)


# --- STOP-5 -----------------------------------------------------------------------------------


def test_stop_5_a_stop_keeps_every_finished_step_and_go_on_repeats_none(desk):
    dice = random.Random(55)
    for case in range(24):
        job = desk.job(desk.tmp / "x.mp4")
        steps = [(f"s{i}", dice.choice([0, 1, 5000, 70_000])) for i in range(dice.randint(1, 8))]
        diary = desk.tmp / f"diary{case}"
        diary.touch()
        plan = dict(work="steps", job=job.id, steps=steps, diary=str(diary))

        def finished():
            return {n for n, _ in steps if queue.read_checkpoint(job, n, 1) is not None and (job.dir / f"{n}.out").exists()}

        kept: set[str] = set()
        for _ in range(dice.randint(1, 4)):  # a person who stops, goes on, and stops again
            stop = {"line": dice.randint(1, 60 + 90 * len(steps))} if dice.random() < 0.75 else {"bytes": dice.randint(45_000, 200_000)}
            at = len(diary.read_text().splitlines())
            code = desk.work(stop, **plan)
            now = finished()
            assert kept <= now, f"case {case} {stop}: the stop lost {kept - now}"
            again = {l.split()[1] for l in diary.read_text().splitlines()[at:]}
            assert not again & kept, f"case {case}: did {again & kept} again"
            for n, size in steps:
                f = job.dir / f"{n}.out"
                assert not f.exists() or f.stat().st_size == size, f"case {case}: {n}.out is torn"
            kept = now
            if code == 0:
                break
        at = len(diary.read_text().splitlines())
        assert desk.work(**plan) == 0, desk.says()
        again = {l.split()[1] for l in diary.read_text().splitlines()[at:]}
        assert again == {n for n, _ in steps} - kept
        assert queue.get_job(job.id).status == "done"


# --- STOP-7 -----------------------------------------------------------------------------------


HALF_UV = """#!{python}
import os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(sys.argv[0]))
open(here + "/asked", "a").write(" ".join(sys.argv[1:]) + "\\n")
code = subprocess.call([{uv!r}] + sys.argv[1:])
if "sync" in sys.argv and os.path.exists(here + "/lose"):
    # a stop in the middle: some packages are there with only some of their files
    for path in open(here + "/lose").read().splitlines():
        os.path.exists(path) and os.unlink(path)
    os.unlink(here + "/lose")
    open(here + "/half", "w").close()
    time.sleep(600)
sys.exit(code)
"""


def _records(venv: Path) -> dict[Path, Path]:
    """Every file that an installed package lists: file -> its package's RECORD."""
    out = {}
    for record in venv.glob("lib/python*/site-packages/*.dist-info/RECORD"):
        for row in csv.reader(record.open(newline="")):
            out[(record.parent.parent / row[0]).resolve()] = record
    return out


CORE = ("certifi", "idna", "httpx", "anyio", "h11", "httpcore")


@pytest.fixture
def install(tmp_path):
    """The app's own first command in a copy of the pipeline whose heavy group is a few small packages."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("needs uv")
    copy = tmp_path / "pipeline"
    shutil.copytree(HERE.parent, copy, ignore=shutil.ignore_patterns(".venv", "tests", "__pycache__", "uv.lock", "vendor"))
    head, rest = (copy / "pyproject.toml").read_text().split("pipeline = [", 1)
    few = 'pipeline = [\n    { include-group = "net" },\n    "certifi",\n    "idna",\n]'
    (copy / "pyproject.toml").write_text(head + few + rest.split("\n]", 1)[1])
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV", "PUBLIKCLIP_FFMPEG", "PYTHONPATH")}
    lock = subprocess.run([uv, "lock"], cwd=copy, env=env, capture_output=True, text=True)
    if lock.returncode:
        pytest.skip("no network and no cache for uv: " + lock.stderr[-200:])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text(HALF_UV.format(python=sys.executable, uv=uv))
    (bin_dir / "uv").chmod(0o755)

    def run(home: Path, lose: list[Path] | None = None) -> str:
        """One CUT IT. With `lose`, the install is stopped with these files not there yet."""
        (bin_dir / "half").unlink(missing_ok=True)
        if lose is not None:
            (bin_dir / "lose").write_text("\n".join(map(str, lose)))
        with open(tmp_path / "out", "wb") as out:
            proc = subprocess.Popen(
                [uv, "--directory", str(copy), "run", "--frozen", "publikclip", "--jsonl", "run", "/no/such/video.mp4"],
                env={**env, "PUBLIKCLIP_HOME": str(home), "PUBLIKCLIP_UV": str(bin_dir / "uv")},
                stdout=out, stderr=out, start_new_session=True,
            )
        end = time.time() + 180
        while proc.poll() is None and not (lose is not None and (bin_dir / "half").exists()):
            assert time.time() < end, (tmp_path / "out").read_text()[-2000:]
            time.sleep(0.02)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        assert lose is None or (bin_dir / "half").exists(), (tmp_path / "out").read_text()[-2000:]
        return (tmp_path / "out").read_text() + "\nuv was asked: " + (bin_dir / "asked").read_text().splitlines()[-1]

    said = run(tmp_path / "home0")
    packages: dict[str, list[Path]] = {}
    for f, record in _records(copy / ".venv").items():
        name = record.parent.name.split("-")[0]
        if name in CORE and f.name != "RECORD":
            packages.setdefault(name, []).append(f)
    assert set(packages) == set(CORE), said

    def whole(said: str, note: object = "") -> None:
        missing = [str(f).split("site-packages/")[-1] for f in _records(copy / ".venv") if not f.exists()]
        assert not missing, f"{note}: {len(missing)} files are missing, such as {missing[:4]}\n{said[-900:]}"
        there = {p.name.split("-")[0] for p in (copy / ".venv").glob("lib/python*/site-packages/*.dist-info")}
        assert set(CORE) <= there, said[-900:]

    return run, whole, packages, lambda: shutil.rmtree(copy / ".venv")


def test_stop_7_the_run_after_a_stopped_install_has_every_file(install, tmp_path):
    run, whole, packages, wipe = install
    dice = random.Random(77)
    for case in range(6):
        wipe()
        for _ in range(dice.randint(1, 2)):  # some people stop the install two times
            lose = []
            for files in packages.values():
                if dice.random() < 0.6:
                    lose += [f for f in dice.sample(files, dice.randint(1, len(files))) if f.name != "METADATA"]
            run(tmp_path / f"home{case + 1}", lose)
        whole(run(tmp_path / f"home{case + 1}"), f"case {case}")


def test_stop_7_also_when_the_stop_hit_before_a_package_had_its_metadata(install, tmp_path):
    """A real uv that is killed leaves this too when it links or copies files one by one (the
    default on Windows, and on a Mac when cache and home are on two disks): 7 of 28 kills."""
    run, whole, packages, _wipe = install
    lose = [f for f in packages["h11"] if f.name in ("METADATA", "__init__.py", "_events.py")]
    assert len(lose) == 3
    (tmp_path / "home0" / ".pipeline_deps_synced").unlink(missing_ok=True)
    run(tmp_path / "home9", lose)
    whole(run(tmp_path / "home9"))
