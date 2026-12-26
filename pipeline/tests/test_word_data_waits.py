"""WAIT-1 and WAIT-2 of docs/INVARIANTS.md for the last thing TRANSCRIBE needs: the word data
(nltk's punkt_tab, 4 MB), which whisperx fetches by itself in the middle of aligning. And
KEEP-1, a rule this file is written for:

KEEP-1. The transcription (minutes to hours of work) is finished at time t. For every later end of
  the run (an error, a cancel, a kill), the next run of the same session starts no speech engine.

The whole internet is a local server (bad_internet.py); nltk's and whisperx's own code asks it,
over TLS, 10 times faster than life. The real word data comes from this computer or, one time, from
nltk's own address. With PUBLIKCLIP_SLOW_TESTS=1 one test runs in real time."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("this bad network was only tried on a Mac", allow_module_level=True)
pytest.importorskip("whisperx")
pytest.importorskip("faster_whisper")

from bad_internet import Internet  # noqa: E402
from test_transcribe_waits import CONNECTION, page_says  # noqa: E402

HERE = Path(__file__).resolve().parent
SPEED = 10
TEXT = ["Hello there my friend. This is the first thing I want to say.", "And this is the second. It is short."]
WORDS = [w for t in TEXT for w in t.split()]
ADDRESS = "https://raw.githubusercontent.com/nltk/nltk_data/gh-pages/packages/tokenizers/punkt_tab.zip"
ENDS = 90  # seconds of this computer: 15 minutes for the person


@pytest.fixture(scope="session")
def word_data(tmp_path_factory) -> bytes:
    places = [os.environ.get("PUBLIKCLIP_PUNKT_ZIP"), Path.home() / "nltk_data/tokenizers/punkt_tab.zip"]
    for place in places:
        if place and Path(place).is_file():
            return Path(place).read_bytes()
    try:
        with urllib.request.urlopen(ADDRESS, timeout=30) as r:
            return r.read()
    except OSError as err:
        pytest.skip(f"no word data here and no internet: {err}")


def shelf(data: bytes):
    """What nltk's address holds: the list of packages, and the word data itself."""
    index = (
        '<?xml version="1.0"?><nltk_data><packages><package id="punkt_tab" name="Punkt Tokenizer Models" subdir="tokenizers" unzip="1" '
        f'size="{len(data)}" unzipped_size="{3 * len(data)}" checksum="{hashlib.md5(data).hexdigest()}" sha256_checksum="{hashlib.sha256(data).hexdigest()}" '  # noqa: S324 - nltk's own
        f'url="{ADDRESS}"/></packages><collections/></nltk_data>'
    ).encode()

    def find(host, path):
        return index if path.endswith("index.xml") else data if "punkt_tab.zip" in path else None

    return find


class Person:
    """One computer with one session; both models are here, the word data is not."""

    def __init__(self, folder: Path, data: bytes, fates=(), then="ok", speed: float = SPEED):
        self.folder, self.speed, self.job = folder, speed, None
        self.net = Internet(folder / "net", shelf(data), fates, then, speed)

    def run(self, *, until=None, limit: float = ENDS, **plan) -> list[dict]:
        """One try. `until()` true: the person cancels (KILL)."""
        plan = {"text": TEXT, "job": self.job, **self.net.plan(), **plan}
        (self.folder / "home").mkdir(exist_ok=True)
        path = self.folder / "plan.json"
        path.write_text(json.dumps(plan))
        clean = {k: v for k, v in os.environ.items() if not re.search("proxy$|^HF_|^NLTK|^TORCH_HOME|^PUBLIKCLIP", k, re.I)}
        home = str(self.folder / "home")
        with open(self.folder / "out", "w") as out, open(self.folder / "err", "w") as err:
            proc = subprocess.Popen([sys.executable, str(HERE / "word_data_worker.py"), str(path)], stdout=out, stderr=err, start_new_session=True,
                                    env={**clean, **self.net.env(), "HOME": home, "PUBLIKCLIP_HOME": home + "/.publikclip"})
        self.timed_out, asked_at, start = False, None, time.monotonic()
        try:
            while proc.poll() is None:
                if self.net.asked and asked_at is None:
                    asked_at = time.monotonic()
                if until and until():
                    break
                # the first import of torch can take minutes on a busy computer; that is not the wait
                if (asked_at and time.monotonic() - asked_at > limit) or time.monotonic() - start > 600:
                    self.timed_out = True
                    break
                time.sleep(0.05)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        rows = [json.loads(line) for line in (self.folder / "out").read_text().splitlines() if line.startswith("{")]
        assert any("ready" in r for r in rows), "TRANSCRIBE never started: " + (self.folder / "err").read_text()[-3000:]
        self.job = next(r["ready"] for r in rows if "ready" in r)
        return rows

    def saw(self) -> str:
        return " | ".join(f"{r['host']}{r['path'] or ''} {r['fate']} sent {r['sent']} silence {r['silence'] and round(r['silence'])}" for r in self.net.asked)


def right(rows: list[dict]) -> bool:
    return rows[-1].get("end") == "done" and rows[-1]["words"] == WORDS


def on_the_page(rows: list[dict]) -> str:
    return next((r["message"] for r in reversed(rows) if "message" in r), "nothing")


def heard(rows: list[dict]) -> int:
    return sum("heard" in r for r in rows)


def bad_try_and_next_try(folder: Path, data: bytes, fates, then, speed=SPEED, limit=ENDS, shown_is_enough=False) -> list[str]:
    """What is wrong for this person, in words. Nothing: [] """
    folder.mkdir(parents=True)
    p = Person(folder, data, fates, then, speed)
    wrong = []
    try:
        first = p.run(limit=limit)
        met, waits = p.saw(), [r["silence"] for r in p.net.asked if r["silence"] is not None]
        if p.timed_out and shown_is_enough and re.search("download", on_the_page(first), re.I):
            pass  # the person sees what it waits for, and can cancel
        elif p.timed_out:
            wrong.append(f"WAIT-1: it waits for ever; the page says {on_the_page(first)!r}")
        else:
            # 5 seconds of this computer for a client that is slow to close its line
            if waits and max(waits) > 60 + 5 * speed:
                wrong.append(f"WAIT-1: {max(waits):.0f} s with no byte")
            if first[-1].get("end") == "error":
                if not first[-1]["error"].startswith("asr: ") or not CONNECTION.search(page_says(first[-1]["error"])):
                    wrong.append(f"the page does not say it is the connection: {page_says(first[-1]['error'])[:300]!r}")
            elif not right(first):
                wrong.append(f"it ends with other words: {first[-1]}")
        if heard(first) != 1:
            wrong.append(f"the speech engine worked {heard(first)} times in the first try")
        p.net.fates, p.net.then = [], "ok"
        second = p.run()
        if not right(second):
            wrong.append(f"the next try, on a good line: {second[-1]}")
        if heard(second):
            wrong.append("KEEP-1: the next try transcribes the whole video again")
        return [f"{w}. Asked: {met}" for w in wrong]
    finally:
        p.net.close()


def everybody(tmp_path: Path, data: bytes, people: dict[str, tuple]) -> None:
    with ThreadPoolExecutor(2) as pool:
        ends = list(pool.map(lambda i_p: bad_try_and_next_try(tmp_path / f"p{i_p[0]}", data, *i_p[1]), enumerate(people.values())))
    wrong = [f"{who}: {w}" for who, all_of_it in zip(people, ends) for w in all_of_it]
    assert not wrong, "\n".join(["", *wrong])


def test_wait_1_keep_1_a_server_that_goes_silent(tmp_path, word_data):
    everybody(tmp_path, word_data, {
        "silent from the first byte": ((), ("silent", "tls")),
        "silent after the question": ((), ("silent", "headers")),
        "the list comes, then half the word data": (("ok",), ("silent", "middle")),
    })


def test_wait_1_keep_1_a_server_that_hangs_up(tmp_path, word_data):
    everybody(tmp_path, word_data, {
        "at once": ((), ("hang up", "tls")),
        "after the question": ((), ("hang up", "headers")),
        "in the middle of the word data": (("ok",), ("hang up", "middle")),
    })


def test_wait_1_keep_1_generated_bad_lines(tmp_path, word_data):
    dice = random.Random(301)
    people = {}
    for i in range(6):
        fate = lambda: (dice.choice(["silent", "hang up"]), dice.choice(["tls", "headers", "middle"]))  # noqa: E731
        fates = [dice.choice(["ok", fate()]) for _ in range(dice.randint(0, 2))]
        then = fate() if dice.random() < 0.6 else "ok"
        people[f"person {i} {fates} then {then}"] = (fates, then)
    everybody(tmp_path, word_data, people)


def test_wait_1_a_very_slow_server(tmp_path, word_data):
    """50 KB a second: slow and alive, about a minute and a half. It must not be given up for lost.
    One byte in 20 seconds: no limit on silence ends it, and it would take two years. The run ends
    by itself, or at the least the page says that it downloads (WAIT-1 is about no byte at all)."""
    p = Person(tmp_path, word_data, then=("slow", 50_000))
    try:
        rows = p.run()
        assert right(rows), f"a slow download was not used: {rows[-1]}. Asked: {p.saw()}"
    finally:
        p.net.close()
    folder = tmp_path / "drip"
    wrong = bad_try_and_next_try(folder, word_data, (), ("drip", 20), shown_is_enough=True)
    assert not wrong, "\n".join(["", *wrong])


def test_wait_2_the_page_shows_that_the_word_data_comes_down(tmp_path, word_data):
    """A minute and a half at "Aligning words…" with a bar that stands still looks like a stuck run."""
    p = Person(tmp_path, word_data, then=("slow", 50_000))
    try:
        rows = p.run()
        if not any(r["sent"] > 1e6 for r in p.net.asked):
            return  # nothing to wait for: the word data came with the app
        said = [r for r in rows if re.search(r"\d+ (of|/) (about )?\d+ MB", r.get("message", ""))]
        assert len({r["message"] for r in said}) >= 2, f"no megabytes on the page, only {sorted({r['message'] for r in rows if 'message' in r})}"
        assert all(r["fraction"] < 0 for r in said), said
        assert rows[-1]["end"] == "done"
    finally:
        p.net.close()


def test_keep_1_a_cancel_while_the_word_data_comes_keeps_the_transcription(tmp_path, word_data):
    dice = random.Random(302)
    for i in range(2):
        (tmp_path / f"c{i}").mkdir()
        p = Person(tmp_path / f"c{i}", word_data, ["ok"] * i, ("silent", "headers" if i == 0 else "middle"))
        try:
            wait = dice.random()
            first = p.run(until=lambda: any(time.monotonic() - r.get("silent since", time.monotonic()) > wait for r in p.net.met("silent")))
            if first[-1].get("end") == "done":
                continue  # the app needs no download here
            p.net.fates, p.net.then = [], "ok"
            second = p.run()
            assert right(second), second[-1]
            assert heard(second) == 0, "the next try transcribes the whole video again"
        finally:
            p.net.close()


def test_keep_1_the_kept_transcription_is_of_this_video_only(tmp_path, word_data):
    p = Person(tmp_path, word_data, then=("hang up", "headers"))
    try:
        p.run()
        p.job, p.net.then = None, "ok"
        other = ["Something else. A different video."]
        rows = p.run(source="/movies/other.mp4", text=other)
        assert rows[-1].get("words") == " ".join(other).split(), rows[-1]
        assert heard(rows) == 1
    finally:
        p.net.close()


def test_wait_1_the_word_data_is_asked_for_one_time_only(tmp_path, word_data):
    """Guard: a second session on the same computer needs no internet."""
    p = Person(tmp_path, word_data)
    try:
        assert right(p.run())
        n, p.job, p.net.then = len(p.net.asked), None, ("silent", "tls")
        rows = p.run(source="/movies/second.mp4")
        assert right(rows), rows[-1]
        assert len(p.net.asked) == n, p.saw()
    finally:
        p.net.close()


@pytest.mark.parametrize("fate", [("silent", "tls"), ("silent", "headers"), ("hang up", "headers")], ids=str)
def test_wait_1_keep_1_the_word_timing_model_of_another_language(tmp_path, word_data, fate):
    """Japanese: its word timing model comes from Hugging Face, asked by transformers itself."""
    p = Person(tmp_path, word_data, then=fate)
    try:
        first = p.run(language="ja", real_align_model=True)
        assert p.net.asked, "it asked for nothing"
        met, wrong = p.saw(), []
        if p.timed_out:
            wrong.append(f"WAIT-1: it waits for ever; the page says {on_the_page(first)!r}")
        elif not CONNECTION.search(page_says(first[-1]["error"])):
            wrong.append(f"the page does not say it is the connection: {page_says(first[-1]['error'])!r} for {first[-1]['error']!r}")
        waits = [r["silence"] for r in p.net.asked if r["silence"] is not None]
        if waits and max(waits) > 60 + 5 * SPEED:
            wrong.append(f"WAIT-1: {max(waits):.0f} s with no byte")
        if heard(p.run(language="ja", real_align_model=True)):
            wrong.append("KEEP-1: the next try transcribes the whole video again")
        assert not wrong, "\n".join(["", *wrong, met])
    finally:
        p.net.close()


TINY = """
import json, sys
from pathlib import Path
from transformers import Wav2Vec2Config, Wav2Vec2CTCTokenizer, Wav2Vec2FeatureExtractor, Wav2Vec2ForCTC, Wav2Vec2Processor
out = Path(sys.argv[1])
vocab = {c: i for i, c in enumerate(["<pad>", "<s>", "</s>", "<unk>", "|", *"abcdefghijklmnopqrstuvwxyz'"])}
(out / "v.json").write_text(json.dumps(vocab))
ear = Wav2Vec2FeatureExtractor(feature_size=1, sampling_rate=16000, padding_value=0.0, do_normalize=True, return_attention_mask=True)
Wav2Vec2Processor(ear, Wav2Vec2CTCTokenizer(str(out / "v.json"), unk_token="<unk>", pad_token="<pad>", word_delimiter_token="|")).save_pretrained(out)
Wav2Vec2ForCTC(Wav2Vec2Config(vocab_size=len(vocab), hidden_size=16, num_hidden_layers=1, num_attention_heads=2, intermediate_size=16,
    conv_dim=(8,) * 7, num_conv_pos_embeddings=16, num_conv_pos_embedding_groups=2, pad_token_id=0)).save_pretrained(out)
"""


@pytest.fixture(scope="session")
def portuguese(tmp_path_factory):
    """A very small word timing model as Hugging Face keeps it: the real kind, with 1 layer."""
    out = tmp_path_factory.mktemp("portuguese")
    subprocess.run([sys.executable, "-c", TINY, str(out)], check=True, capture_output=True)

    def find(host, path):
        if "/api/models/" in path:
            return b"[]" if "/tree/" in path else json.dumps({"id": "pt", "sha": "5" * 40, "tags": [], "siblings": []}).encode()
        file = out / path.split("?")[0].rsplit("/", 1)[-1]
        return file.read_bytes() if "/resolve/" in path and file.is_file() else None

    return find


@pytest.mark.parametrize("before", [False, True], ids=["first video", "a later video, all models are here"])
def test_wait_1_keep_1_the_questions_about_a_word_timing_model(tmp_path, word_data, portuguese, before):
    """Every language but five has its word timing model at Hugging Face. The files come well; the
    question ABOUT the model (which chat templates does it have?), which transformers asks at every
    start, meets a silent line."""
    p = Person(tmp_path, word_data)
    words = shelf(word_data)
    p.net.find = lambda host, path: portuguese(host, path) or words(host, path)
    plan = {"language": "pt", "real_align_model": True}
    try:
        if before:
            rows = p.run(**plan)
            assert right(rows), f"on a good line: {rows[-1]}. Asked: {p.saw()}"
            p.job = None
        p.net.asked.clear()
        p.net.by_path = lambda path: ("silent", "headers") if "/api/models/" in path else None
        first = p.run(**plan, source="/movies/next.mp4")
        met, wrong = p.saw(), []
        if p.timed_out:
            wrong.append(f"WAIT-1: it waits for ever; the page says {on_the_page(first)!r}")
        elif first[-1]["end"] == "error" and before:
            wrong.append(f"all models are here, and it needs the internet: {first[-1]}")
        elif first[-1]["end"] == "error" and not CONNECTION.search(page_says(first[-1]["error"])):
            wrong.append(f"the page does not say it is the connection: {first[-1]}")
        if not right(first):
            p.net.by_path = lambda _path: None
            second = p.run(**plan, source="/movies/next.mp4")
            if not right(second):
                wrong.append(f"the next try, on a good line: {second[-1]}")
            if heard(second):
                wrong.append("KEEP-1: the next try transcribes the whole video again")
        assert not wrong, "\n".join(["", *wrong, met])
    finally:
        p.net.close()


@pytest.mark.skipif(not os.environ.get("PUBLIKCLIP_SLOW_TESTS"), reason="takes up to 6 minutes of real time")
def test_wait_1_in_real_time(tmp_path, word_data):
    wrong = bad_try_and_next_try(tmp_path / "p", word_data, ("ok",), ("silent", "middle"), speed=1, limit=330)
    assert not wrong, "\n".join(["", *wrong])
    shutil.rmtree(tmp_path / "p")
