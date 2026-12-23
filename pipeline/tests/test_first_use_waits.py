"""WAIT-3, a rule this file is written for: every wait of a run for the internet has an end, not only
those in TRANSCRIBE (WAIT-1).

WAIT-3. For each question a step of the run asks the internet: a line that brings no byte ends in an
  error or a next try within 5 minutes, and the number of tries is finite.

The product's own code for each thing a run fetches or asks outside TRANSCRIBE, against a line that
goes silent (bad_internet.py), 20 times faster than life. TRANSCRIBE itself: test_transcribe_waits.py
and test_word_data_waits.py. yt-dlp's own work is a program of its own, stopped after 2 silent minutes.

    python test_first_use_waits.py <plan.json>      is the process under test"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEED = 20


def under_test(plan: dict) -> None:
    sys.path[:0] = [str(HERE), str(HERE.parent)]
    import bad_internet

    bad_internet.enter(plan)
    from publikclip_pipeline import config
    from publikclip_pipeline.ingest import ytdlp
    from publikclip_pipeline.models import registry, specs
    from publikclip_pipeline.render import ffmpeg_bin
    from publikclip_pipeline.scoring import llm

    config.ensure_home()
    ffmpeg_bin._KEG_CANDIDATES = []  # noqa: SLF001 - a computer with no ffmpeg
    schema = {"type": "object", "properties": {"score": {"type": "number"}}}
    work = {
        "INGEST: yt-dlp": lambda: ytdlp.ensure_ytdlp(lambda *_: None),
        "INGEST and RENDER: ffmpeg": lambda: ffmpeg_bin.ensure_capable(lambda *_: None),
        "SPEAKERS: speaker model": lambda: registry.ensure(specs.CAMPPLUS, lambda *_: None),
        "LISTEN: sound model, with a second server": lambda: registry.ensure(specs.PANNS_CNN14_MAX, lambda *_: None),
        "DIRECT: face model": lambda: registry.ensure(specs.ULTRAFACE, lambda *_: None),
        "JUDGE: publik API": lambda: llm.make_client("publik").generate_json("which moment is best?", schema),
        "JUDGE: own Gemini key": lambda: llm.make_client("gemini").generate_json("which moment is best?", schema),
    }[plan["work"]]
    print("ready", flush=True)
    try:
        end = f"it gave {work()}"
    except Exception as err:  # noqa: BLE001 - as the step runner does
        end = f"{type(err).__name__}: {err}"
    print(end, flush=True)
    os._exit(0)


if __name__ == "__main__":
    under_test(json.loads(Path(sys.argv[1]).read_text()))

import pytest  # noqa: E402

if sys.platform == "win32":
    pytest.skip("this bad network was only tried on a Mac", allow_module_level=True)

from bad_internet import Internet  # noqa: E402

WORKS = [
    "INGEST: yt-dlp",
    pytest.param("INGEST and RENDER: ffmpeg", marks=pytest.mark.skipif(sys.platform != "darwin", reason="the static ffmpeg of the Mac")),
    "SPEAKERS: speaker model", "LISTEN: sound model, with a second server", "DIRECT: face model", "JUDGE: publik API", "JUDGE: own Gemini key",
]


@pytest.mark.parametrize("work", WORKS)
def test_wait_3_a_silent_line_never_holds_a_run_for_ever(tmp_path, work):
    dice = random.Random(work)
    where = dice.sample(["tls", "headers", "middle"], 3)
    # the first tries meet different silences, then the line is dead for good
    net = Internet(tmp_path / "net", lambda _host, _path: b"x" * 300_000, [("silent", w) for w in where], ("silent", where[0]), SPEED)
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "plan.json").write_text(json.dumps({**net.plan(), "work": work}))
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "PUBLIKCLIP_HOME": str(home / ".publikclip"), "PUBLIK_API_KEY": "pk_test",
           "PUBLIKCLIP_GEMINI_API_KEY": "key", "DO_NOT_TRACK": "1", **net.env()}
    start = time.monotonic()
    try:
        with open(tmp_path / "out", "w") as out, open(tmp_path / "err", "w") as err:
            # one try and its rests, three times, with room for a busy computer
            subprocess.run([sys.executable, str(HERE / "test_first_use_waits.py"), str(tmp_path / "plan.json")], stdout=out, stderr=err, env=env, timeout=150)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{work} waits for ever: {net.asked}")
    finally:
        net.close()
    said = (tmp_path / "out").read_text().splitlines()
    assert len(said) == 2, (tmp_path / "err").read_text()[-2000:]
    assert net.asked, f"it asked for nothing: {said}"
    silences = [r["silence"] for r in net.asked if r["silence"] is not None]
    assert silences and max(silences) <= 300 + 5 * SPEED, f"{silences}, {time.monotonic() - start:.0f} s"
    assert len(net.asked) < 20, len(net.asked)
