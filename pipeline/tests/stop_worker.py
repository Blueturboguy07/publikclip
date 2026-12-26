"""One piece of real pipeline work in its own process, for test_stop_anywhere.py to stop.

    python stop_worker.py <plan.json>

The plan says which work, and where the stop hits:
  "line": n   SIGKILL to this process at the n-th line of publikclip code (n huge: never; the
              count of lines is written to <plan>.lines at the end)
  "bytes": n  the system kills this process when any file it writes passes n bytes
The other stops come from outside: the fake ffmpeg in the plan's folder hangs or dies in the
middle of a file, and the test then kills the whole process group, as CANCEL does.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

plan_path = Path(sys.argv[1])
plan = json.loads(plan_path.read_text())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publikclip_pipeline import config  # noqa: E402
from publikclip_pipeline.jobs import queue  # noqa: E402

lines = 0


def _count(frame, event, _arg):
    global lines
    if event == "line":
        lines += 1
        if lines == plan["line"]:
            os.kill(os.getpid(), signal.SIGKILL)
    return _count


def _watch(frame, _event, _arg):
    return _count if "publikclip_pipeline" in frame.f_code.co_filename else None


def armed(work):
    if plan.get("bytes"):
        import resource

        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
        resource.setrlimit(resource.RLIMIT_FSIZE, (plan["bytes"], plan["bytes"]))
    if plan.get("line"):
        sys.settrace(_watch)
    try:
        return work()
    finally:
        sys.settrace(None)
        if plan.get("line"):
            Path(str(plan_path) + ".lines").write_text(str(lines))


def ctx(stage: str, prior: dict) -> queue.StageContext:
    job = queue.get_job(plan["job"])
    settings = config.Settings.from_json({**json.loads(job.settings_json), **plan.get("settings", {})})
    return queue._ctx_for(  # noqa: SLF001 - as the other stage tests do
        queue.StageContext(job=job, settings=settings, progress=lambda *_: None), stage, prior
    )


def ingest():
    from publikclip_pipeline.ingest.stage import IngestStage

    armed(lambda: IngestStage().run(ctx("ingest", {})))


def events():
    from publikclip_pipeline.events import stage
    from publikclip_pipeline.models import registry

    dummy = Path(plan["home"]) / "model"
    dummy.write_bytes(b"model")
    stage.registry.ensure = lambda spec, progress, **_: dummy
    assert registry.ensure is stage.registry.ensure

    class Enough(Exception):
        """the sound file is there; the models are another test's work"""

    def no_model(*_a, **_k):
        raise Enough

    from publikclip_pipeline.vendor.panns import models as panns

    panns.load_model = no_model
    stage.panns_models = panns

    def work():
        try:
            stage.EventsStage().run(ctx("events", plan["prior"]))
        except (Enough, queue.StageError):
            pass

    armed(work)


def diarize():
    import numpy as np

    from publikclip_pipeline.diarize import campplus, stage

    dummy = Path(plan["home"]) / "model"
    dummy.write_bytes(b"model")
    stage.registry.ensure = lambda spec, progress, **_: dummy
    campplus.load_model = lambda *_a, **_k: object()

    def embed(*args, **_k):
        windows = next(a for a in args if isinstance(a, list))
        out = np.random.default_rng(1).normal(size=(len(windows), 192)).astype(np.float32)
        out[: len(out) // 2] += 5
        return out

    campplus.embed_windows = embed
    armed(lambda: stage.DiarizeStage().run(ctx("diarize", plan["prior"])))


def render():
    from publikclip_pipeline.render.stage import RenderStage

    data = armed(lambda: RenderStage().run(ctx("render", plan["prior"])))
    queue.write_checkpoint(queue.get_job(plan["job"]), "render", RenderStage.schema_version, data)


def edit():
    from publikclip_pipeline.edits import render_clip

    armed(lambda: render_clip.render_clip_edit(queue.get_job(plan["job"]).dir, plan["clip"], lambda *_: None))


def tools():
    from publikclip_pipeline.render import ffmpeg_bin

    ffmpeg_bin._STATIC_BASE = plan["server"] + "/{arch}/{tool}.zip"  # noqa: SLF001
    ok = armed(lambda: ffmpeg_bin.ensure_capable())
    sys.exit(0 if ok else 5)


def model():
    from publikclip_pipeline.models import registry

    spec = registry.ModelSpec(name="m", filename="w.bin", url=plan["server"], approx_mb=1, sha256=plan["sha256"], label="test model")
    armed(lambda: registry.ensure(spec, lambda *_: None, sleep=lambda _s: None))


def steps():
    """Generated steps: each one writes a file, and a line in a diary at its start and end."""
    diary = Path(plan["diary"])

    def note(text):
        with open(diary, "a") as f:
            f.write(text + "\n")

    def step(name, size):
        class Step(queue.Stage):
            schema_version = 1

            def run(self, c):
                note("start " + name)
                c.emit(0.5, "half")
                out = c.job_dir / (name + ".out")
                with queue.whole_file(out) as part:
                    Path(part).write_bytes(b"x" * size)
                note("end " + name)
                return {"path": str(out), "size": size, "text": "é" * size}

            def artifacts_ok(self, c, data):
                return Path(data["path"]).exists()

        Step.name = name
        return Step()

    job = queue.get_job(plan["job"])
    armed(lambda: queue.run_stages(job, [step(n, s) for n, s in plan["steps"]], lambda *_: None))


{f.__name__: f for f in (ingest, events, diarize, render, edit, tools, model, steps)}[plan["work"]]()
