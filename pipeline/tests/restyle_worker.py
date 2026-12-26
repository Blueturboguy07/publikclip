"""The real command line of publikclip in a process of its own, for test_restyle_cancel.py to stop.

    python restyle_worker.py <plan.json>      plan["args"]: what the app gives to `publikclip --jsonl`

Real: the command line, the job store, the step runner, DIRECT's director, the captions, RENDER,
the clip edit. Stand-ins: ffmpeg and ffprobe (test_restyle_cancel.py), and what looks at faces in
the picture: two people talk, one on the left and one on the right, in turns.

The plan says where the stop hits, if it hits:
  "look": k   DIRECT waits for ever when it looks at its k-th clip (it writes <plan>.reached)
  "line": n   SIGKILL at the n-th line of publikclip code; the count is in <plan>.lines at the end
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

plan_path = Path(sys.argv[1])
plan = json.loads(plan_path.read_text())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publikclip_pipeline import cli, config  # noqa: E402
from publikclip_pipeline.camera import asd, detect  # noqa: E402
from publikclip_pipeline.models import registry  # noqa: E402

lines = looks = 0


def _count(_frame, event, _arg):
    global lines
    if event == "line":
        lines += 1
        if lines == plan["line"]:
            os.kill(os.getpid(), signal.SIGKILL)
    return _count


def _watch(frame, _event, _arg):
    return _count if "publikclip_pipeline" in frame.f_code.co_filename else None


def two_people(_media, start, end, *_):
    global looks
    looks += 1
    if looks == plan.get("look"):
        Path(str(plan_path) + ".reached").write_text("DIRECT")
        for _ in range(3000):
            time.sleep(0.1)
        os._exit(9)
    n = int((end - start) * asd.ASD_FPS)
    half = asd.ASD_FPS * 3  # the other one talks every 3 s

    def person(x, first):
        talks = [4.0 if (f // half) % 2 == first else -4.0 for f in range(n)]
        return asd.ScoredTrack(start=0, centres=[x] * n, centres_y=[0.4] * n, areas=[0.05] * n, scores=talks)

    return asd.AsdAnalysis([person(0.25, 0), person(0.75, 1)], n, [], asd.ASD_FPS)


weights = config.ensure_home() / "models" / "weights"
weights.write_bytes(b"weights")
registry.ensure = lambda *_a, **_k: weights
detect.FaceDetector = asd.FaceDetector = lambda *_: object()
asd.AsdModel = lambda *_: object()
asd.analyze_clip = two_people
(config.home_dir() / ".pipeline_deps_synced").write_text("ok")

if plan.get("line"):
    sys.settrace(_watch)
code = cli.main(["--jsonl", *plan["args"]])
sys.settrace(None)
Path(str(plan_path) + ".lines").write_text(str(lines))
sys.exit(code)
