"""WAIT-1 and WAIT-2 of docs/INVARIANTS.md: TRANSCRIBE on bad networks, and its progress line.

A local server plays Hugging Face and PyTorch's download server: it stops in the middle of a
file and stays silent, breaks the line, or says it is busy. The product's own timeouts run, 20
times faster (transcribe_worker.py). With PUBLIKCLIP_SLOW_TESTS=1 one test runs in real time."""

from __future__ import annotations

import http.server
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("this bad network was only tried on a Mac", allow_module_level=True)
pytest.importorskip("faster_whisper")
pytest.importorskip("torchaudio")

HERE = Path(__file__).resolve().parent
SHA = "0123456789abcdef0123456789abcdef01234567"
SPEED = 20


class BadNet:
    """One server per person. `plans[kind]` is what each GET of a model file meets, in turn:
    a number: that share of the file, then silence; "break": some bytes, then the line closes;
    "busy": 503; "ok". After the last one comes `then`."""

    def __init__(self, plans: dict[str, list], then: str | float = "ok", mb: float = 3, speech_mb: float | None = None):
        self.files = {"speech": os.urandom(int((speech_mb or mb) * 1e6)), "timing": os.urandom(int(mb * 1e6))}
        self.plans, self.then = plans, then
        self.asked: list[tuple[str, int]] = []  # (kind, first byte asked for)
        self.gone = threading.Event()
        net = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self):
                self.answer(head=True)

            def do_GET(self):
                self.answer(head=False)

            def send(self, code, body=b"", **headers):
                self.send_response(code)
                for k, v in {"content-length": len(body), **headers}.items():
                    self.send_header(k.replace("_", "-"), str(v))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def answer(self, head):
                if "/api/models/" in self.path:
                    files = ["config.json", "model.bin", "tokenizer.json", "vocabulary.json", "preprocessor_config.json"]
                    repo = self.path.split("/api/models/")[1].split("/revision")[0]
                    return self.send(200, json.dumps({"id": repo, "sha": SHA, "siblings": [{"rfilename": f} for f in files]}).encode(), content_type="application/json")
                if "/resolve/" in self.path and not self.path.endswith("model.bin"):
                    return self.send(200, b"{}", etag='"%s"' % self.path.split("/")[-1], x_repo_commit=SHA)
                kind = "speech" if "/resolve/" in self.path else "timing"
                body = net.files[kind]
                first = int((re.match(r"bytes=(\d+)-", self.headers.get("range", "")) or [0, 0])[1])
                tag = {"etag": '"%s"' % kind, "x_repo_commit": SHA, "accept_ranges": "bytes"}
                if head:
                    self.send_response(200)
                    for k, v in {**tag, "content_length": len(body)}.items():
                        self.send_header(k.replace("_", "-"), str(v))
                    return self.end_headers()
                net.asked.append((kind, first))
                plan = net.plans.get(kind, [])
                fate = plan.pop(0) if plan else net.then
                if fate == "busy":
                    return self.send(503)
                rest = body[first:]
                self.send_response(206 if first else 200)
                for k, v in {**tag, "content_length": len(rest)}.items():
                    self.send_header(k.replace("_", "-"), str(v))
                if first:
                    self.send_header("content-range", f"bytes {first}-{len(body) - 1}/{len(body)}")
                if fate != 0:
                    self.end_headers()
                share = {"ok": 1.0, "break": 0.4}.get(fate, fate)
                try:
                    self.wfile.write(rest[: int(len(rest) * share)])
                    self.wfile.flush()
                except OSError:
                    return
                if fate == "break":
                    self.close_connection = True
                    self.connection.close()
                elif fate != "ok":
                    net.gone.wait(600)  # not one more byte, and the line stays open
                    self.close_connection = True

            def log_message(self, *_):
                pass

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except (OSError, ValueError):
                    self.close_connection = True

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.gone.set()
        self.server.shutdown()


def transcribe(net: BadNet, home: Path, speed: float = SPEED, limit: float = 90, env: dict | None = None, **plan) -> list[dict]:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "plan.json"
    path.write_text(json.dumps({
        "server": f"http://127.0.0.1:{net.server.server_port}", "speed": speed, "segments": 4,
        "model_bytes": len(net.files["speech"]), "align_bytes": len(net.files["timing"]), **plan,
    }))
    clean = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy") and not k.startswith("HF_") and k != "TORCH_HOME"}
    try:
        r = subprocess.run([sys.executable, str(HERE / "transcribe_worker.py"), str(path)], capture_output=True, text=True,
                           timeout=limit, env={**clean, "PUBLIKCLIP_HOME": str(home), **(env or {})})
    except subprocess.TimeoutExpired as err:
        pytest.fail(f"TRANSCRIBE waits for ever on {plan}: {(err.stdout or b'')[-400:]}")
    rows = [json.loads(line) for line in r.stdout.splitlines() if line.startswith("{")]
    assert rows and "end" in rows[-1], r.stderr[-3000:]
    return rows


def seconds(rows, speed=SPEED) -> float:
    return (rows[-1]["t"] - next(r["ready"] for r in rows if "ready" in r)) * speed


def wait_seconds(rows) -> float:
    """Simulated time the product truly spent waiting on the network or sleeping between tries."""
    return float(rows[-1]["wait_s"])


def page_says(error: str) -> str:
    """What the person reads when a run ends with this error (app/src/runhelp.ts)."""
    node = shutil.which("node")
    if not node:
        return "Network call failed while transcribing speech. Check your internet connection and retry." if re.search("tim|connect|internet", error, re.I) else error
    script = "const {explainStop} = await import(process.argv[1]); const s = explainStop(process.argv[2], 'asr'); console.log(s.title + ' ' + s.advice)"
    r = subprocess.run([node, "--input-type=module", "-e", script, (HERE.parents[1] / "app/src/runhelp.ts").as_uri(), error], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


CONNECTION = re.compile(
    r"^(?!(?s:.*)\b(?:video|api\s+key|key|model)\b)(?-i:(?!.*\bTRANSCRIBE\b))"
    r"(?=.*while transcribing speech)"
    r"(?=.*(?:network|internet|connection|online))"
    r"(?=.*(?:retry|try again))",
    re.I | re.S,
)


def test_wait_1_no_download_waits_for_ever_and_the_next_try_goes_on(tmp_path):
    dice = random.Random(101)

    def fate():
        return dice.choice([0, 0.3, 0.8, dice.random(), "break", "busy"])

    people = []
    for i in range(10):
        dead = dice.choice(["speech", "timing"])
        if i < 6:  # the line is gone for good: it must give up
            plans, then = {"speech": [], "timing": []}, {dead: 0.5}
            plans[dead] = [dice.choice([0.4, 0.6, 0.9])] + [0.0] * 40
        else:  # a bad line that comes back
            plans, then = {k: [fate() for _ in range(dice.randint(0, 2))] for k in ("speech", "timing")}, {}
        people.append((i, dead, plans, bool(then)))

    def person(args):
        i, dead, plans, gives_up = args
        net = BadNet(plans, speech_mb=40)  # Hugging Face's code keeps what it has in pieces of 10 MB
        try:
            first = transcribe(net, tmp_path / f"p{i}")
            tries = len(net.asked)
            net.plans = {}
            net.asked.clear()
            second = transcribe(net, tmp_path / f"p{i}") if first[-1]["end"] == "error" else None
            return i, dead, gives_up, first, tries, second, list(net.asked), len(net.files[dead])
        finally:
            net.close()

    with ThreadPoolExecutor(4) as pool:
        for i, dead, gives_up, first, tries, second, asked, size in pool.map(person, people):
            who = f"person {i}, {dead}, {tries} tries, wait {wait_seconds(first):.0f} s (real {seconds(first, 1):.1f} s): {first[-1]}"
            # -1 is a socket with no limit; if anything waited on one, transcribe() above failed
            waits = [v for v in first[-1]["waits"] if v > 0]
            assert waits and max(waits) <= 60, f"a wait of over 60 s. {who}"
            assert tries < 20, who
            if gives_up:
                assert first[-1]["end"] == "error", who
                # WAIT-1: "within about 4 minutes" (240 s + small margin), counting only network waits and sleeps
                assert 0 < wait_seconds(first) <= 260, who
                # Separate generous real-time guard so a real hang still fails
                assert seconds(first, 1) < 90, who
                assert CONNECTION.search(page_says(first[-1]["error"])), f"{page_says(first[-1]['error'])} {who}"
                assert first[-1]["error"].startswith("asr: "), who
            if second:
                assert second[-1]["end"] == "done", f"the next try: {second[-1]}"
                kinds = [b for k, b in asked if k == dead]
                if gives_up:
                    assert kinds and kinds[0] > 0.15 * size, f"the next try starts the file again from 0: {kinds}. {who}"


def test_the_word_timing_model_is_found_when_the_computer_has_its_own_torch_home(tmp_path):
    """People who work with PyTorch have TORCH_HOME set. The model must land where torch.hub looks,
    or torch.hub downloads it a second time, with no word and no time limit."""
    net = BadNet({"speech": [], "timing": []}, mb=0.2)
    try:
        rows = transcribe(net, tmp_path / "home", env={"TORCH_HOME": str(tmp_path / "my-torch")})
    finally:
        net.close()
    assert rows[-1]["end"] == "done", rows[-1]


def test_a_download_shows_its_megabytes_and_no_percentage(tmp_path):
    # both models come in pieces, so there is time to look
    net = BadNet({"speech": [0.4], "timing": [0.4]}, mb=30)
    try:
        rows = transcribe(net, tmp_path / "home", speed=10)
    finally:
        net.close()
    assert rows[-1]["end"] == "done"
    said = [r for r in rows if "message" in r]
    mb = [r for r in said if re.search(r"\d+ (of|/) (about )?\d+ MB", r["message"])]
    assert len({r["message"] for r in mb}) >= 2, said
    assert all(r["fraction"] < 0 for r in mb), mb
    when = [i for i, r in enumerate(rows) if "loaded" in r]
    before_speech = [r for r in rows[: when[0]] if r in mb]
    before_timing = [r for r in rows[when[0]: when[1]] if r in mb]
    assert before_speech and before_timing, "each of the two downloads shows its megabytes"


@pytest.mark.parametrize("low_memory", [False, True])
def test_wait_2_the_percentage_never_goes_down(tmp_path, low_memory):
    dice = random.Random(202)
    cases = []
    for _ in range(8):
        cases.append(dict(
            segments=dice.choice([1, 2, 7, 60, 400]),
            language=dice.choice(["en", "fr", "de"]),
            # some computers run out of memory on the way: the stage goes on with a smaller model
            memory_fails_after=[dice.random() for _ in range(dice.choice([1, 2]) if low_memory else 0)],
        ))

    def one(args):
        i, case = args
        net = BadNet({"speech": [], "timing": []}, mb=0.2)
        try:
            return case, transcribe(net, tmp_path / f"c{i}", **case)
        finally:
            net.close()

    with ThreadPoolExecutor(4) as pool:
        for case, rows in pool.map(one, enumerate(cases)):
            assert rows[-1]["end"] == "done", (case, rows[-1])
            shown = [r for r in rows if "fraction" in r and r["fraction"] >= 0]
            top = 0.0
            for r in shown:
                assert r["fraction"] >= top - 1e-9, f"{case}: fell from {top:.2f} to {r['fraction']:.2f} at {r['message']!r}"
                top = max(top, r["fraction"])
                if re.search("align", r["message"], re.I):
                    assert 0.7 - 1e-9 <= r["fraction"] <= 0.99 + 1e-9, r
                elif re.search("transcrib", r["message"], re.I):
                    assert r["fraction"] <= 0.7 + 1e-9, r
            assert [r["fraction"] for r in shown].count(1.0) <= 1 and all(r["fraction"] < 1 for r in shown[:-1])
            if case["segments"] >= 7:
                assert len({round(r["fraction"], 3) for r in shown}) >= 6, f"{case}: it does not move"


@pytest.mark.skipif(not os.environ.get("PUBLIKCLIP_SLOW_TESTS"), reason="takes 5 minutes of real time")
def test_wait_1_in_real_time(tmp_path):
    def dead(kind):
        net = BadNet({kind: [0.5] + [0.0] * 40})
        try:
            return kind, transcribe(net, tmp_path / kind, speed=1, limit=400)
        finally:
            net.close()

    with ThreadPoolExecutor(2) as pool:
        for kind, rows in pool.map(dead, ("speech", "timing")):
            assert rows[-1]["end"] == "error" and CONNECTION.search(page_says(rows[-1]["error"])), rows[-1]
            assert seconds(rows, 1) < 270, f"{kind}: {seconds(rows, 1):.0f} s"
