"""Posting schedule rules PS4 to PS9 when things go wrong part way (docs/POSTING_SCHEDULE.md, owner decision 2026-12-22).

Written from the spec, its Clarifications, the PS section of docs/INVARIANTS.md, INTERFACES.md and the public docstrings.
The source of the warm-up lane, the schedule, the pacing, the loop and the submit lane was not read. The normal days
are in test_posting_schedule_ps4_ps9.py; here is what happens after a failure, a notice, a restart or an edited list.

The lane and the posters run for real, only the outside is replaced:
  * making a warm-up: yt-dlp, ffmpeg and the render engine (`clip._run_pipeline`, the seam the older suites use). The fake
    footage files say which seconds of which video they hold, so a clip's record can be compared with what it shows;
  * posting: the Studio upload (`youtube.upload_short`), the look at the channel's list (`post.recheck_unknown`) and the
    logged-out look at YouTube. `Channel.live` is the truth: what is on YouTube, whatever the bot wrote down.
A restart is a `Killed` that no `except Exception` can swallow, after which every connection is dropped and opened anew.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, seed, strategies as st

from loopkit import _patch_everywhere, neutralize_stages
from schedulekit import A, GAP, FakeYouTube, account, day, video_url
from schedulekit import world as plain_world
from test_posting_schedule_ps4_ps9 import NO_WARMUP, NOTICES, SEED, StudioPage, props, stock

W, P = "warmup", "paid"
C = "yt_clips3"
CLAIM, BLOCK, STRIKE = NOTICES
CLEAN = "Checks complete. No issues found."
CHECKING = "Checking 40% ... 3 minutes left"
V = video_url("recovery")


class Killed(BaseException):
    """The process dies here."""


@contextmanager
def world(tmp: Path, accounts=None, **k):
    """The small world of schedulekit.py. Its databases do not wait for the disk: hundreds are made here, none must last."""
    from autoclip import db

    real = db.connect

    def connect(cfg):
        conn = real(cfg)
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    with pytest.MonkeyPatch.context() as mp:
        _patch_everywhere(mp, real, connect)
        with plain_world(tmp, accounts, **k) as bot:
            yield bot


TITLES = ["He bet the whole company on one phone call", "Why the champion walked away at his peak",
          "A single punch ended the longest streak", "The doctor said she would never sing again",
          "Nobody believed this garage would beat Detroit", "What the astronaut heard behind the hatch",
          "Losing everything taught him to cook", "Three words saved the entire mission",
          "The shark circled back for another look", "Inside the vault they found only letters"]


def listed(bot, account_ids=(A,), **k) -> dict:
    """A reviewed item with a title of its own: an account never repeats a hook."""
    return bot.list_item(accounts=account_ids, title=TITLES[len(bot.items)], **k)


# ================================================================================================ restart anywhere
class Mortal:
    """A database connection whose process dies at the `box.left`-th database step, counted over all connections."""

    def __init__(self, real, box) -> None:
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_box", box)

    def _step(self) -> None:
        box = self._box
        box.steps += 1
        if box.left is not None and box.steps > box.left:
            raise Killed(f"database step {box.steps}")

    def __getattr__(self, name):
        found = getattr(self._real, name)
        if name in ("execute", "executemany", "executescript", "commit"):
            def call(*a, **k):
                self._step()
                return found(*a, **k)
            return call
        return found

    def __setattr__(self, name, value) -> None:
        setattr(self._real, name, value)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, kind, exc, tb):
        if kind is Killed:
            # The process already died inside `with conn:`: only rollback runs during unwind, never a commit or write.
            self._real.rollback()
            return False
        try:
            self._step()
        except Killed:
            self._real.rollback()
            raise
        return self._real.__exit__(kind, exc, tb)


def dies(bot, work, left: int | None) -> int:
    """Run `work()` in a process that dies after `left` database steps (None: it lives). Returns the steps it made. The
    bot is started again afterwards."""
    box = SimpleNamespace(steps=0, left=left)
    connect, real = bot.db.connect, bot.conn
    opened = []

    def mortal_connect(*a, **k):
        opened.append(connect(*a, **k))
        return Mortal(opened[-1], box)

    with pytest.MonkeyPatch.context() as mp:
        _patch_everywhere(mp, connect, mortal_connect)
        bot.conn = Mortal(real, box)
        try:
            work()
        except Killed:
            pass
        finally:
            bot.conn = real
    for conn in opened:
        try:
            conn.close()
        except Exception:  # noqa: BLE001  opened on a thread that is gone
            pass
    restart(bot)
    return box.steps


def restart(bot) -> None:
    """What was not committed is lost, the settings are read again."""
    from autoclip import config

    bot.conn.rollback()
    bot.conn.close()
    bot.cfg = config.load()
    bot.conn = bot.db.connect(bot.cfg)


def pass_once(bot, submit: bool = False) -> None:
    """One pass of the bot after which a clip left in the middle, an unclear upload and a blocked video are looked at."""
    bot.loop.recover_orphaned_posting_clips(bot.conn, bot.cfg, bot.now)
    bot.loop.recheck_stage(bot.conn, bot.cfg, bot.now)
    bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
    bot.tick(submit)


def run_days(bot, days: int = 1, step: int = 20, submit: bool = False, restarts: bool = False) -> None:
    """Pass after pass from now to the end of the day, `days` days long. The nights, when nothing may go out, are skipped."""
    today = (bot.now + timedelta(hours=2, minutes=45)).astimezone(bot.tz).date()  # after 21:15 it is the next day's turn
    for d in (today + timedelta(days=i) for i in range(days)):
        bot.clock.set(max(bot.now, bot.when(d, "08:30")))
        while bot.now <= bot.when(d, "21:10"):
            pass_once(bot, submit)
            if restarts:
                restart(bot)
            bot.clock.advance(timedelta(minutes=step))


# ================================================================================================ making a warm-up
class DownloadError(Exception):
    """As yt-dlp raises it."""


# What the video host answers when it refuses the bot, and what an ordinary broken download looks like.
REFUSED = {"403": "ERROR: unable to download video data: HTTP Error 403: Forbidden",
           "429": "ERROR: [youtube] Unable to download API page: HTTP Error 429: Too Many Requests",
           "bot check": "ERROR: [youtube] Sign in to confirm you\u2019re not a bot. Use --cookies-from-browser or --cookies "
                        "for the authentication."}
ORDINARY = {"fails": "ERROR: unable to download video data: The read operation timed out",
            "half": "ERROR: unable to download video data: 4096 bytes read, 90112 more expected"}


class Maker:
    """yt-dlp, ffmpeg and the render engine. `trouble[step]` lists what goes wrong at the next runs of that step. `asked`:
    the videos the bot asked the video host for, in order."""

    def __init__(self, bot) -> None:
        import yt_dlp

        from autoclip import clip

        self.bot, self.trouble = bot, {"download": [], "cut": [], "render": []}
        self.runs = {"download": 0, "cut": 0, "render": 0}
        self.asked: list[str] = []
        self.shown: dict[bytes, tuple[str, float, float]] = {}  # what a rendered file shows: video, from, to
        self.half_files_rendered: list[str] = []
        self.free_choice = (200.0, 230.0)  # what the engine takes from a video without a reviewed moment
        self.look_up = yt_dlp.YoutubeDL
        maker = self

        class YoutubeDL:
            def __init__(self, opts=None, *_a, **_k):
                self.opts = opts or {}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def extract_info(self, url, download=True, **_k):
                if not download or "outtmpl" not in self.opts:
                    return maker.look_up().extract_info(url)
                path = maker._download(self.opts["outtmpl"], url)
                return {"id": url[-11:], "title": "a video", "duration": 1000, "ext": "mp4", "extractor": "youtube",
                        "webpage_url": url, "requested_downloads": [{"filepath": str(path), "_filename": str(path)}]}

            def prepare_filename(self, info, *_a, **_k):
                return str(maker._path(self.opts["outtmpl"], info["webpage_url"]))

            def download(self, urls):
                for url in [urls] if isinstance(urls, str) else urls:
                    maker._download(self.opts["outtmpl"], url)
                return 0

        yt_dlp.YoutubeDL = YoutubeDL
        bot.mp.setattr(subprocess, "run", self._command)
        bot.mp.setattr(clip, "_run_pipeline", self._engine)

    def _next(self, step: str) -> str | None:
        self.runs[step] += 1
        return self.trouble[step].pop(0) if self.trouble[step] else None

    @staticmethod
    def _write(path: Path, **holds) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(holds).ljust(4096))

    @staticmethod
    def _path(template, url: str) -> Path:
        template = template if isinstance(template, str) else template["default"]
        return Path(template.replace("%(extractor)s", "youtube").replace("%(id)s", url[-11:]).replace("%(ext)s", "mp4"))

    def _download(self, template, url: str) -> Path:
        """As yt-dlp does it: a broken download leaves a .part file, a file that is there already is not fetched again."""
        path = self._path(template, url)
        part = path.with_name(path.name + ".part")
        self.asked.append(url[-11:])
        trouble = self._next("download")
        if trouble in ("half", "killed"):
            self._write(part, video=url[-11:], start=0, length=40, half=True)
        if trouble == "killed":
            raise Killed("during the download")
        if trouble:
            raise DownloadError({**ORDINARY, **REFUSED}[trouble])
        if not path.exists():
            self._write(path, video=url[-11:], start=0, length=1000)
            part.unlink(missing_ok=True)
        return path

    def _command(self, cmd, *_a, **_k):
        exe = Path(str(cmd[0])).name.lower()
        if "ffprobe" in exe:
            seconds = json.loads(Path(cmd[-1]).read_text())["length"]
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{seconds}\n", stderr="")
        assert "ffmpeg" in exe, f"unexpected program {cmd[0]}"
        value = {flag: cmd[cmd.index(flag) + 1] for flag in ("-ss", "-t", "-i")}
        whole, out = json.loads(Path(value["-i"]).read_text()), Path(cmd[-1])
        start, length = whole["start"] + float(value["-ss"]), float(value["-t"])
        trouble = self._next("cut")
        half = bool(whole.get("half") or trouble)
        self._write(out, video=whole["video"], start=start, length=length / 2 if trouble else length, half=half)
        if trouble == "killed":
            raise Killed("during the cut")
        if trouble == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1800)
        code = 1 if trouble else 0
        return subprocess.CompletedProcess(cmd, code, stdout="", stderr="Conversion failed!" if code else "")

    def _engine(self, _cfg, source, _options_file):
        from autoclip.clip import NoSpeech, NoUsableClip

        footage = json.loads(Path(source.path).read_text())
        if footage.get("half"):
            self.half_files_rendered.append(str(source.path))
        trouble = self._next("render")
        if trouble in ("fails", "killed", "no speech", "no usable clip"):
            raise {"fails": RuntimeError("the render engine stopped with exit code 1"), "killed": Killed("rendering"),
                   "no speech": NoSpeech("no dialogue found"), "no usable clip": NoUsableClip("no clip passed")}[trouble]
        job = self.bot.tmp / "jobs" / f"job-{self.runs['render']}"
        job.mkdir(parents=True)
        reviewed = [i for i in self.bot.items if i["url"][-11:] == footage["video"] and i.get("start") is not None
                    and footage["start"] <= i["start"] and i["end"] <= footage["start"] + footage["length"]]
        want = (reviewed[0]["start"], reviewed[0]["end"]) if reviewed else self.free_choice
        begin = max(0.0, want[0] - footage["start"])
        end = min(footage["length"], want[1] - footage["start"])
        words = f"story{self.runs['render']} nobody{self.runs['render']} expected{self.runs['render']}"
        outputs = []
        if trouble != "nothing":
            mp4 = job / "clip0.mp4"
            data = f"{job.name} {footage}".encode() * 40
            mp4.write_bytes(data)
            self.shown[data] = (footage["video"], footage["start"] + begin, footage["start"] + end)
            outputs = [{"clip": 0, "path": str(mp4), "duration": end - begin, "score": 88.0, "best_platform": "youtube",
                        "originality": ["context_card"], "caption_preset": "bold", "card_style": "a", "phash": "",
                        "segments": [{"start": begin, "end": end}]}]
        (job / "render.json").write_text(json.dumps({"outputs": outputs}))
        (job / "score.json").write_text(json.dumps({"clips": [{"summary": words}] * len(outputs)}))
        return job, {"ok": True}

    # -------------------------------------------------------------------------------------------- the lane at work
    def once(self) -> str | None:
        """One turn of the lane: the next job, if there is one. A job may raise: the loop survives any stage failure."""
        picked = self.bot.warmup.pick_job(self.bot.conn, self.bot.cfg, self.bot.now)
        if picked is None:
            return None
        try:
            return str(self.bot.warmup.run_job(self.bot.conn, self.bot.cfg, *picked, self.bot.now))
        except Exception as e:  # noqa: BLE001
            return f"raised {e!r}"

    def keep_trying(self, hours: float, account_id: str = A, want: int = 1) -> int:
        """A turn every 30 minutes until `want` warm-ups are ready. Returns how many are."""
        until = self.bot.now + timedelta(hours=hours)
        while (n := ready_count(self.bot, account_id)) < want and self.bot.now < until:
            self.once()
            self.bot.clock.advance(timedelta(minutes=30))
        return n


def ready_count(bot, account_id: str = A) -> int:
    acct = next(a for a in bot.cfg.accounts if a.id == account_id)
    return len(bot.warmup.ready(bot.conn, bot.cfg, acct)[0])


def waiting_warmups(bot) -> list:
    """Clips without a campaign that could still go out."""
    return bot.conn.execute("SELECT id, path FROM clips WHERE campaign_id = '' AND status IN ('ready', 'posting')").fetchall()


def assert_records_are_true(bot, maker) -> None:
    """Every warm-up that waits or went out has its permission record (PS8), and that record names the seconds the clip
    really shows, which are the reviewed ones."""
    assert maker.half_files_rendered == [], "a half finished file was rendered"
    ids = {r["id"] for r in waiting_warmups(bot)} | {p["clip"] for p in bot.posts() if p["campaign"] == ""}
    for cid in ids:
        row = bot.conn.execute("SELECT * FROM warmups WHERE clip_id=?", (cid,)).fetchone()
        assert row is not None, f"clip {cid} waits without a permission record"
        path = Path(bot.conn.execute("SELECT path FROM clips WHERE id=?", (cid,)).fetchone()[0])
        video, start, end = maker.shown[path.read_bytes()]
        spans = json.loads(row["moment_json"])
        assert len(spans) == 1 and spans[0] == pytest.approx([start, end]), "the record names other seconds than the clip shows"
        (item,) = [i for i in bot.items if i["url"][-11:] == video and (i.get("start") is None or i["start"] < end and start < i["end"])]
        if item.get("start") is not None:
            assert item["start"] - 2 <= start and end <= item["end"] + 2, "more than the reviewed moment"
        assert row["source_url"][-11:] == video
        assert (row["person"], row["permission_url"], row["permission_quote"]) == (
            item["person"], item["permission_url"], item["permission_quote"])


@pytest.fixture
def made(tmp_path):
    with world(tmp_path, [account(), account(C)]) as bot:
        yield bot, Maker(bot)


BREAKS = [("download", t) for t in ("fails", "half", "killed", *REFUSED)] + [("cut", t) for t in ("fails", "timeout", "killed")] + [
    ("render", t) for t in ("fails", "killed")]


def turn(bot, maker) -> None:
    """One turn of the lane. A process that dies in it is started again."""
    try:
        maker.once()
    except Killed:
        restart(bot)


@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize("step, trouble", BREAKS, ids=[f"{s} {t}" for s, t in BREAKS])
def test_a_warmup_that_broke_part_way_is_made_again(made, step, trouble, times):
    """Broken once or twice, then fine: one clip of the reviewed moment, with its true record, posted exactly once."""
    bot, maker = made
    bot.list_item(url=V, moment=(300, 330))
    maker.trouble[step] = [trouble] * times
    for _ in range(100):
        turn(bot, maker)
        if not maker.trouble[step]:
            break
        assert waiting_warmups(bot) == [] and ready_count(bot) == 0, "nothing was made, so nothing is in stock"
        bot.clock.advance(timedelta(minutes=30))
    assert not maker.trouble[step], "it was never tried again"
    assert maker.keep_trying(hours=36) == 1, "a passing fault must not cost the clip"
    assert_records_are_true(bot, maker)
    run_days(bot, 2)
    (post,) = bot.posts()
    assert (post["kind"], post["campaign"], post["account"]) == (W, "", A)


@pytest.mark.parametrize("step", ["cut", "render"])
def test_the_moment_edited_between_two_tries_is_the_one_that_is_made(made, step):
    """The footage of the first try must not end up under the new moment."""
    bot, maker = made
    item = bot.list_item(url=V, moment=(300, 330))
    maker.trouble[step] = ["killed"]
    turn(bot, maker)
    item.update(start=600, end=640)
    bot._write_list()
    assert maker.keep_trying(hours=36) == 1
    assert_records_are_true(bot, maker)
    (row,) = bot.conn.execute("SELECT moment_json FROM warmups").fetchall()
    assert json.loads(row[0]) == [[600.0, 640.0]]


def test_a_broken_try_at_an_item_without_a_moment_records_what_the_clip_shows(made):
    bot, maker = made
    item = bot.list_item(url=V)
    del item["start"], item["end"]
    bot._write_list()
    maker.trouble.update(download=["half"], render=["fails"])
    assert maker.keep_trying(hours=36) == 1
    assert_records_are_true(bot, maker)
    assert json.loads(bot.conn.execute("SELECT moment_json FROM warmups").fetchone()[0]) == [[200.0, 230.0]]


def job_steps(tmp_path) -> int:
    with world(tmp_path) as bot:
        maker = Maker(bot)
        bot.list_item(url=V, moment=(300, 330))
        return dies(bot, maker.once, None)


def test_a_restart_at_any_database_step_of_the_job_loses_nothing(tmp_path):
    """The process dies before the 1st, 2nd, ... last database step of the job. Afterwards the clip exists once, with its
    record, and is posted once. No clip is ever left waiting without a permission record."""
    steps = job_steps(tmp_path / "count")
    assert steps > 5
    for left in range(steps):
        with world(tmp_path / f"dies-{left}") as bot:
            maker = Maker(bot)
            bot.list_item(url=V, moment=(300, 330))
            dies(bot, maker.once, left)
            assert maker.keep_trying(hours=36) == 1, f"no clip after a restart at step {left} of {steps}"
            assert_records_are_true(bot, maker)
            run_days(bot, 2, step=60)
            assert bot.kinds() == [W], f"after a restart at step {left}"


@pytest.mark.parametrize("verdict", ["no speech", "no usable clip", "nothing", "no download"])
def test_an_item_that_never_works_does_not_hold_up_the_next_one(made, verdict):
    """However often one item fails, the others are made, for this account and for the other one, and nothing is stopped."""
    bot, maker = made
    bad = listed(bot, url=video_url("neverworks"))
    good = [listed(bot, (who,)) for who in (A, A, C)]
    engine, download = maker._engine, maker._download

    def picky_download(template, url):
        if verdict == "no download" and url[-11:] == bad["url"][-11:]:
            maker.trouble["download"].insert(0, "fails")
        return download(template, url)

    maker._download = picky_download

    def picky(cfg, source, options):
        if bad["url"][-11:] == json.loads(Path(source.path).read_text())["video"]:
            maker.trouble["render"].insert(0, verdict)
        return engine(cfg, source, options)

    from autoclip import clip
    bot.mp.setattr(clip, "_run_pipeline", picky)
    assert maker.keep_trying(hours=12, want=2) == 2 and maker.keep_trying(hours=12, account_id=C) == 1
    assert_records_are_true(bot, maker)
    urls = {r[0][-11:] for r in bot.conn.execute("SELECT source_url FROM warmups")}
    assert urls == {i["url"][-11:] for i in good}
    assert bot.warmup.stopped(bot.conn, A) is None and bot.warmup.stopped(bot.conn, C) is None


@pytest.mark.parametrize("step, trouble", [("download", "fails"), ("download", "half"), ("cut", "fails"), ("render", "fails")])
def test_while_one_item_waits_for_its_next_try_the_next_one_is_made(made, step, trouble):
    """"Keep at least 2 days of warm-ups ready": the turn after a failure is not lost to waiting. An ordinary download
    failure (a timeout, a broken file) pauses nothing."""
    bot, maker = made
    broken, fine = listed(bot), listed(bot)
    maker.trouble[step] = [trouble]
    turn(bot, maker)
    assert maker.trouble[step] == [] and ready_count(bot) == 0
    bot.clock.advance(timedelta(minutes=1))
    turn(bot, maker)
    assert [r[0][-11:] for r in bot.conn.execute("SELECT source_url FROM warmups")] == [fine["url"][-11:]]
    assert maker.keep_trying(hours=12, want=2) == 2, f"the broken one follows later: {broken['url']}"


@pytest.mark.parametrize("answer", ["fails", *REFUSED])
def test_an_outage_of_half_a_day_does_not_use_up_the_reviewed_list(made, answer):
    """"Keep at least 2 days of warm-ups ready": when YouTube answers again, the reviewed items are still there. (Refused
    with 403: one try an hour, taken in turn, is 3 of its own for each of the 4 items, and the 4th gives an item up.)"""
    bot, maker = made
    for _ in range(4):
        listed(bot)
    maker.trouble["download"] = [answer] * 10_000
    for _ in range(24):
        turn(bot, maker)
        bot.clock.advance(timedelta(minutes=30))
    assert ready_count(bot) == 0
    maker.trouble["download"] = []
    assert maker.keep_trying(hours=36, want=1) == 1, "every reviewed item was given up during the outage"


# Ruling of 2026-12-22: when the video host refuses a download (403, 429, bot check) all warm-up downloads pause for an
# hour, the next turn after that takes another item first. 4 answers of 403 of its own give an item up, the others never.
def tries(bot, maker, turns: int, minutes: int = 61) -> list[str]:
    """`turns` turns of the lane, more than an hour apart. Returns the video asked for in each turn that asked for one."""
    out = []
    for _ in range(turns):
        before = len(maker.asked)
        maker.once()
        asked = dict.fromkeys(maker.asked[before:])
        assert len(asked) <= 1, "one turn is one item"
        out += asked
        bot.clock.advance(timedelta(minutes=minutes))
    return out


@pytest.mark.parametrize("answer", REFUSED)
def test_a_refusal_pauses_every_warmup_download_for_an_hour(made, answer):
    """For every item and every account, also across a restart. Then another item comes first."""
    bot, maker = made
    items = [listed(bot), listed(bot), listed(bot, (C,))]
    maker.trouble["download"] = [answer]
    maker.once()
    (refused,) = dict.fromkeys(maker.asked)
    maker.asked.clear()
    maker.trouble["download"] = []
    for minute in range(1, 60):
        bot.clock.advance(timedelta(minutes=1))
        maker.once()
        assert maker.asked == [], f"the host was asked again {minute} minutes after it refused"
        if minute == 30:
            restart(bot)
    bot.clock.advance(timedelta(minutes=2))
    maker.once()
    assert maker.asked and refused not in maker.asked, "61 minutes later the next turn takes another item"
    assert maker.keep_trying(hours=12, want=2) == 2 and maker.keep_trying(hours=12, account_id=C) == 1
    assert {r[0][-11:] for r in bot.conn.execute("SELECT source_url FROM warmups")} == {i["url"][-11:] for i in items}


def test_an_item_is_given_up_after_4_answers_of_403_of_its_own(made):
    bot, maker = made
    bad = listed(bot)["url"][-11:]
    maker.trouble["download"] = ["403"] * 10_000
    assert tries(bot, maker, 48) == [bad] * 4
    maker.trouble["download"] = []
    listed(bot)
    assert maker.keep_trying(hours=12) == 1, "the next item is not concerned"
    assert bad not in str([tuple(r) for r in bot.conn.execute("SELECT source_url FROM warmups")])


@pytest.mark.parametrize("answer", ["429", "bot check"])
def test_a_bot_check_or_429_never_gives_an_item_up(made, answer):
    bot, maker = made
    item = listed(bot)["url"][-11:]
    maker.trouble["download"] = [answer] * 10_000
    asked = tries(bot, maker, 72)
    assert set(asked) == {item} and len(asked) > 8
    maker.trouble["download"] = []
    assert maker.keep_trying(hours=36) == 1


@seed(SEED)
@props(25)
@given(answers=st.lists(st.sampled_from(sorted(REFUSED)), max_size=9), two=st.booleans())
def test_property_only_its_own_403_answers_count_against_an_item(answers, two):
    """Any row of refusals, for one item or two in turn, then the host answers again: an item is made exactly when fewer than
    4 of its own answers were a 403."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp)) as bot:
        maker = Maker(bot)
        items = [listed(bot)["url"][-11:] for _ in range(1 + two)]
        own = dict.fromkeys(items, 0)
        for answer in answers:
            maker.trouble["download"] = [answer] * 100
            for _ in range(24):  # hours: an item may have a wait of its own
                if asked := tries(bot, maker, 1):
                    own[asked[0]] += answer == "403"
                    break
        maker.trouble["download"] = []
        alive = {i for i in items if own[i] < 4}
        maker.keep_trying(hours=48, want=len(alive))
        assert {r[0][-11:] for r in bot.conn.execute("SELECT source_url FROM warmups")} == alive, own


def test_waiting_warmups_survive_the_clean_up(made):
    """The janitor runs for days while clips wait and after they are posted: file, clip and record are still there."""
    from autoclip import janitor

    bot, maker = made
    for _ in range(4):
        listed(bot)
    assert maker.keep_trying(hours=12, want=4) == 4
    waiting = waiting_warmups(bot)
    for _ in range(4):
        run_days(bot)
        bot.clock.set(bot.when(bot.now.date() + timedelta(days=1)))
        janitor.sweep(bot.conn, bot.cfg, bot.now)
    posted = {p["clip"] for p in bot.posts()}
    assert len(posted) == 4 == len(waiting), "2 a day on two days, or 1 a day later on: every file was still there"
    kept = bot.conn.execute("SELECT person, source_url, permission_url, permission_quote FROM warmups").fetchall()
    assert len(kept) == 4 and all(all(str(v).strip() for v in row) for row in kept), "PS8: the record stays after posting"


# ================================================================================================ how an upload can end
class Site(FakeYouTube):
    """Also: a private video, and the page that asks a visitor to prove they are not a robot."""

    def handle(self, transport, request):
        import httpx

        url = str(request.url)
        found = re.search(r"(?:v%3D|v=|shorts/|shorts%2F|embed/|vi/)([\w-]{11})", url)
        state = self.state.get(found.group(1) if found else "", "public")
        if state not in ("private", "robot check"):
            return super().handle(transport, request)
        self.asked.append(url)
        if "oembed" in url:
            return httpx.Response(403 if state == "private" else 429, text="no", request=request)
        reason = "This is a private video" if state == "private" else "Sign in to confirm you\u2019re not a bot"
        play = {"status": "LOGIN_REQUIRED", "reason": reason, "messages": [reason]}
        body = json.dumps({"playabilityStatus": play, "videoDetails": {}}, separators=(",", ":"))
        return httpx.Response(200, text=f"<html><script>var ytInitialPlayerResponse = {body};</script></html>", request=request)


class Channel:
    """The real post() on a fake Studio. `next[clip]` lists how its next uploads end, the default is a clean publish:
      "step"                 a step fails before the Publish click
      any status line        what Studio's checks say instead of "No issues found"
      "unclear, on air"      Publish was clicked, the answer never came, the video is there
      "unclear, not there"   the same, but nothing was published
      "dies before", "dies at", "dies after" the Publish click: the process ends there
    `live` is what is really on YouTube. `sees_list` False: the bot cannot find its video on the channel page."""

    def __init__(self, bot) -> None:
        from autoclip import post
        from autoclip.post import browser, youtube
        from autoclip.types import PostResult

        self.bot, self.next, self.live, self.tried, self.sees_list = bot, {}, [], [], True
        bot.youtube = Site()

        def upload_short(_ctx, _page, *, video, title, mark_unknown, clean_checks_only=False, **_k):
            clip = Path(video).stem
            self.tried.append(clip)
            end = self.next.get(clip, []).pop(0) if self.next.get(clip) else "fine"
            if end == "step":
                raise browser.StepError("the title field did not appear")
            if clean_checks_only:
                line = end if end[:5] in ("Check", "Copyr") else CLEAN
                ticks = iter(range(0, 10**6, 60))
                youtube.wait_clean_checks(StudioPage(line), None, limit_seconds=600, clock=lambda: next(ticks),
                                          sleep=lambda _s: None)
            if end == "dies before":
                raise Killed(end)
            mark_unknown()
            if end == "dies at":
                raise Killed(end)
            vid = f"live{len(self.live):07d}"
            if end != "unclear, not there":
                self.live.append(SimpleNamespace(clip=clip, vid=vid, title=title, at=bot.now))
            if end == "dies after":
                raise Killed(end)
            if end.startswith("unclear"):
                raise browser.ShareUnknown("the dialog closed without a link")
            return youtube.Outcome(post_url=f"https://www.youtube.com/shorts/{vid}", post_id=vid, notes=[])

        def recheck_unknown(_cfg, conn, key, *, caption, hashtags):
            """Found: the row becomes published. Not found: it stays unknown."""
            clip = conn.execute("SELECT clip_id FROM posts WHERE idempotency_key=?", (key,)).fetchone()[0]
            seen = [v for v in self.live if v.clip == clip] if self.sees_list else []
            if not seen:
                return PostResult(status="unknown", error="not found on the channel")
            url = f"https://www.youtube.com/shorts/{seen[0].vid}"
            conn.execute("UPDATE posts SET status='published', post_url=?, post_id=?, verified_public=1, short_confirmed=1, "
                         "error=NULL WHERE idempotency_key=?", (url, seen[0].vid, key))
            conn.commit()
            return PostResult(status="published", post_url=url, post_id=seen[0].vid, verified_public=True, short_confirmed=True)

        bot.mp.setattr(youtube, "upload_short", upload_short)
        _patch_everywhere(bot.mp, post.recheck_unknown, recheck_unknown)
        bot.mp.setattr(youtube, "check_short", lambda *_a, **_k: True)

    def account_of(self, clip: str) -> str:
        row = self.bot.conn.execute("SELECT account_id FROM warmups WHERE clip_id=?", (clip,)).fetchone()
        return row[0] if row else self.bot.conn.execute("SELECT account_id FROM posts WHERE clip_id=?", (clip,)).fetchone()[0]

    def days(self, account_id: str = A) -> dict[int, str]:
        """What is on YouTube, per schedule day: "WP" is a warm-up and then a paid post."""
        out = {}
        for v in self.live:
            if self.account_of(v.clip) == account_id:
                n = (v.at.astimezone(self.bot.tz).date() - day(1)).days + 1
                out[n] = out.get(n, "") + v.clip[0].upper()
        return out


    def owner(self, *words: str) -> None:
        from autoclip import cli

        cli.main(["warmups", *words])
        restart(self.bot)

    def until_tried(self, clip: str) -> None:
        while clip not in self.tried:
            self.bot.clock.set(max(self.bot.now, self.bot.when(self.bot.now.date(), "08:40")))
            pass_once(self.bot)
            self.bot.clock.advance(timedelta(minutes=20))


    def is_day(self, account_id: str, n: int, want: str) -> bool:
        """Day n went as wanted ("?" after a letter: that post may be missing). Posting times are drawn at random, so the
        last post may also be missing when 180 minutes and the drawn delay no longer fit into the day (PS4)."""
        got = self.days(account_id).get(n, "")
        if re.fullmatch(want, got):
            return True
        last = [v.at for v in self.live if self.account_of(v.clip) == account_id and v.at.date() == day(n)][-1:]
        late = bool(last) and last[0] + GAP + timedelta(hours=1) > self.bot.when(day(n), "21:00")
        return late and len(want) == 2 and got == want[0]


@pytest.fixture
def aired(tmp_path, marketplace_page, public):
    marketplace_page("Submitted")
    with world(tmp_path, [account(), account(C)], real_post=True) as bot:
        yield bot, Channel(bot)


def assert_told_and_stopped(bot, account_id: str = A, others=(C,)) -> None:
    assert bot.warmup.stopped(bot.conn, account_id), "a claim, block or strike stops the warm-ups of the account"
    assert "warm-ups stopped" in bot.owner_was_told() and account_id in bot.owner_was_told(), "and is reported"
    for other in others:
        assert bot.warmup.stopped(bot.conn, other) is None, "no other account is concerned"


def assert_the_channel_is_in_order(bot, ch) -> None:
    """What holds on YouTube itself after any trouble: PS4 spacing and limit, PS7 one use, PS5 money separation."""
    assert len({v.clip for v in ch.live}) == len(ch.live), "a clip is on YouTube twice"
    for who in {ch.account_of(v.clip) for v in ch.live}:
        times = [v.at for v in ch.live if ch.account_of(v.clip) == who]
        assert all(b - a >= GAP for a, b in zip(times, times[1:])), f"{who}: closer than 180 minutes: {times}"
        assert all(len(kinds) <= 2 for kinds in ch.days(who).values())
    warm = {p["id"] for p in bot.posts() if p["kind"] == W}
    assert not warm & {s[0] for s in bot.submissions()}, "a warm-up was submitted to a campaign"
    assert all(p["campaign"] == "" for p in bot.posts() if p["kind"] == W)


# ================================================================================================ ends x notices
# The first warm-up of account A is uploaded on day 3 (2 warm-ups due), days 4 and 5 are mixed, day 6 is paid.
# Expected: what is on A's channel on days 3, 4 and 5, W a warm-up, P a paid post. "?" after a letter: it may be missing.
NORMAL, STOPPED = ("WW", "WP", "WP"), ("W", "P", "P")
HELD_STOPPED = ("", "P", "P")
STOPPED_A_DAY_LATER = ("WW", "W?P", "P")  # private counts after 24 hours of that answer: around 13:00 on day 4
AFTER_STRIKE = ("W", "", "P?")  # stopped for 48 hours, then half volume: day 5 has a paid post when there is time left
LOST = ("W", "W?P?", "WP")  # the account waits up to 24 hours (and the next look) for an answer
UNCLEAR_LINE = "Checks complete. Something went wrong."
STORIES = {
    ("held back", "none"): NORMAL, ("held back", "claim"): HELD_STOPPED, ("held back", "block"): HELD_STOPPED,
    ("held back", "strike"): ("", "", "P?"), ("held back", "unclear"): NORMAL, ("held back", "still checking"): NORMAL,
    ("published", "none"): NORMAL, ("published", "claim"): STOPPED, ("published", "block"): STOPPED,
    ("published", "private"): STOPPED_A_DAY_LATER, ("published", "strike"): AFTER_STRIKE, ("published", "unclear"): NORMAL,
    ("published", "robot check"): NORMAL,
    ("unknown, found", "none"): NORMAL, ("unknown, found", "claim"): STOPPED, ("unknown, found", "block"): STOPPED,
    ("unknown, found", "private"): STOPPED_A_DAY_LATER, ("unknown, found", "strike"): AFTER_STRIKE,
    ("unknown, found", "unclear"): NORMAL,
    ("lost", "none"): LOST, ("lost", "claim"): ("W", "P?", "P"), ("lost", "strike"): AFTER_STRIKE,
}
HELD_BY = {"none": "step", "claim": CLAIM, "block": BLOCK, "strike": STRIKE, "unclear": UNCLEAR_LINE, "still checking": CHECKING}


def notice_arrives(bot, ch, clip: str, notice: str) -> None:
    """A notice about a video that is out: read by the logged-out look, or seen in Studio and entered by the owner."""
    if notice == "claim":
        ch.owner("--stop", A, "--reason", "copyright claim in Studio")
    elif notice == "strike":
        ch.owner("--stop", A, "--reason", "copyright strike in Studio", "--strike")
    elif notice != "none":
        (video,) = [v for v in ch.live if v.clip == clip]
        bot.youtube.state[video.vid] = {"block": "blocked", "unclear": "down"}.get(notice, notice)


WITHOUT_RESTARTS = [("held back", "none"), ("held back", "claim"), ("published", "block"), ("unknown, found", "none"),
                    ("lost", "none")]
CELLS = [(*k, True) for k in STORIES] + [(*k, False) for k in WITHOUT_RESTARTS]


@pytest.mark.parametrize("end, notice, restarts", CELLS,
                         ids=[f"{e} + {n}{', restart after every pass' if again else ''}" for e, n, again in CELLS])
def test_every_end_of_an_upload_with_every_notice(aired, end, notice, restarts):
    bot, ch = aired
    first = bot.add_warmup()
    stock(bot, warmups=6, paid=11)
    stock(bot, warmups=6, account_id=C)
    ch.next[first] = {"held back": [HELD_BY.get(notice)], "published": [], "unknown, found": ["unclear, on air"],
                      "lost": ["unclear, on air"]}[end]
    ch.sees_list = end != "lost"
    bot.go(day(3), "12:00")  # a bot started at noon posts at once: there is time for the second warm-up of the day
    ch.until_tried(first)
    if end != "held back":
        for _ in range(3):  # an hour later
            pass_once(bot)
            bot.clock.advance(timedelta(minutes=20))
        notice_arrives(bot, ch, first, notice)
    last = 6 if notice == "strike" else 5  # after a strike the paid posts need a day more to be back
    run_days(bot, last - 2, submit=True, restarts=restarts)

    seen = ch.days(A)
    for n, want in zip((3, 4, 5), STORIES[end, notice]):
        assert ch.is_day(A, n, want), f"day {n}: {seen}, expected {STORIES[end, notice]}"
    assert "P" in seen.get(last, ""), f"paid posts go on in the end: {seen}"
    for n, want in zip((3, 4, 5), NORMAL):
        assert ch.is_day(C, n, want), f"the other account, day {n}: {ch.days(C)}"
    # a failed step and unfinished checks are tried again, unclear text is a verdict on the clip: the other one took its slot
    assert ch.tried.count(first) == (2 if (end, notice) in (("held back", "none"), ("held back", "still checking")) else 1)
    if notice in ("claim", "block", "strike", "private"):
        assert_told_and_stopped(bot)
    else:
        assert bot.warmup.stopped(bot.conn, A) is None, "nothing here is a claim, block or strike"
    assert_the_channel_is_in_order(bot, ch)
    record = bot.conn.execute("SELECT person, source_url, permission_url, permission_quote FROM warmups WHERE clip_id=?",
                              (first,)).fetchone()
    assert all(str(v).strip() for v in record), "PS8: the record outlives the trouble"


# ================================================================================================ the same trouble again
@pytest.mark.parametrize("line", [CHECKING, UNCLEAR_LINE], ids=["still checking", "unclear"])
def test_checks_of_one_video_that_never_come_clean_stop_no_paid_post(aired, line):
    """Studio has no clean answer for one warm-up, try after try. That is neither a claim nor a fault of the bot: the paid
    posts of the account go on (PS6) and the other account notices nothing."""
    bot, ch = aired
    first = bot.add_warmup()
    stock(bot, warmups=6, paid=8)
    stock(bot, warmups=6, account_id=C)
    ch.next[first] = [line] * 10_000
    bot.go(day(3))
    run_days(bot, 3)
    assert first not in {v.clip for v in ch.live}
    assert ch.tried.count(first) == 1 if line == UNCLEAR_LINE else 1 < ch.tried.count(first) <= 3, "docs/INVARIANTS.md"
    assert ch.is_day(A, 3, "WW" if line == UNCLEAR_LINE else "WW?"), f"the day's other clips take the slot: {ch.days(A)}"
    assert all(ch.is_day(C, n, want) for n, want in zip((3, 4, 5), NORMAL)), f"the other account: {ch.days(C)}"
    assert "P" in ch.days(A).get(4, "") and "P" in ch.days(A).get(5, ""), f"the paid posts: {ch.days(A)}"
    assert bot.warmup.stopped(bot.conn, A) is None


def test_a_claim_on_each_of_three_accounts_stops_warmups_there_and_nothing_else(tmp_path, marketplace_page, public):
    marketplace_page("Submitted")
    names = [A, "yt_two", "yt_three"]
    with world(tmp_path, [account(n) for n in (*names, C)], real_post=True) as bot:
        ch = Channel(bot)
        for who in (*names, C):
            clips = [bot.add_warmup(who) for _ in range(5)]
            if who != C:
                ch.next[clips[0]] = [CLAIM]
        stock(bot, paid=14)
        bot.go(day(3))
        run_days(bot, 3)
        for who in names:
            assert_told_and_stopped(bot, who)
            assert ch.days(who) == {4: "P", 5: "P"}, f"{who}: {ch.days(who)}, PS6: paid posts continue"
        assert all(ch.is_day(C, n, want) for n, want in zip((3, 4, 5), NORMAL)), f"{ch.days(C)}"


def test_two_lost_uploads_in_a_row_cost_two_moments_and_nothing_more(aired):
    bot, ch = aired
    first, second = bot.add_warmup(), bot.add_warmup()
    stock(bot, warmups=5, paid=6)
    stock(bot, warmups=9, account_id=C)
    ch.next.update({first: ["unclear, not there"], second: ["unclear, not there"]})
    bot.go(day(1))
    run_days(bot, 5)
    assert ch.tried.count(first) == ch.tried.count(second) == 1, "an unclear upload is never uploaded again"
    assert bot.warmup.stopped(bot.conn, A) is None
    assert "P" in ch.days(A)[4] and ch.is_day(A, 5, "WP")
    assert all(ch.is_day(C, n, want) for n, want in enumerate(["WW", "WW", "WW", "WP", "WP"], 1)), f"{ch.days(C)}"


@pytest.mark.parametrize("which", [0, 1, 2], ids=["the first", "one in the middle", "the last"])
def test_a_block_on_any_of_the_recent_warmups_is_noticed(aired, which):
    """"A copyright claim, block or strike on any warm-up": not only on the oldest or the newest one."""
    bot, ch = aired
    stock(bot, warmups=8, paid=4)
    bot.go(day(1), "12:00")
    run_days(bot, 2)
    mine = [v for v in ch.live if ch.account_of(v.clip) == A]
    assert len(mine) >= 3
    bot.youtube.state[mine[which].vid] = "blocked"
    pass_once(bot)
    assert_told_and_stopped(bot)


@pytest.mark.parametrize("on_air", [True, False], ids=["on air", "not there"])
def test_a_clip_with_an_unclear_upload_is_never_stock_again(aired, on_air):
    """It may be on YouTube, so it is used (PS7). No pass, restart or clean-up of clips left in the middle brings it back
    (docstring of recover_orphaned_posting_clips), while it is unknown and after it is given up as lost."""
    bot, ch = aired
    clip = bot.add_warmup()
    ch.next[clip], ch.sees_list = ["unclear, on air" if on_air else "unclear, not there"], False
    bot.go(day(1), "12:00")
    ch.until_tried(clip)
    seen = set()
    for _ in range(40):
        restart(bot)
        bot.clock.advance(timedelta(hours=1))
        assert clip not in str(bot.loop.recover_orphaned_posting_clips(bot.conn, bot.cfg, bot.now)), "freed for posting"
        pass_once(bot)
        seen.add(bot.conn.execute("SELECT status FROM posts WHERE clip_id=?", (clip,)).fetchone()[0])
        assert ready_count(bot) == 0
        assert bot.conn.execute("SELECT status FROM clips WHERE id=?", (clip,)).fetchone()[0] != "ready"
    assert seen == {"unknown", "lost"} and ch.tried == [clip]


@pytest.mark.parametrize("notice", ["claim", "block"])
def test_allowed_again_by_the_owner_then_a_second_claim(aired, notice):
    """`--allow` brings warm-ups back, not the clip that had the claim. A new claim stops them again, just the same."""
    bot, ch = aired
    clips = [bot.add_warmup() for _ in range(6)]
    stock(bot, warmups=6, account_id=C)
    ch.next[clips[0]] = [HELD_BY[notice]]
    ch.next[clips[1]] = [HELD_BY[notice]]
    bot.go(day(1))
    run_days(bot)
    assert_told_and_stopped(bot)
    ch.owner("--allow", A)
    run_days(bot)
    assert_told_and_stopped(bot)
    assert ch.days(A) == {} and ch.tried.count(clips[0]) == ch.tried.count(clips[1]) == 1
    ch.owner("--allow", A)
    run_days(bot)
    assert ch.is_day(A, 3, "WW") and not {clips[0], clips[1]} & {v.clip for v in ch.live}


def look_every_hour(bot, hours: int) -> int | None:
    """The bot looks at its videos every hour. Returns after how many hours the warm-ups of A were stopped, or None."""
    for n in range(hours + 1):
        bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
        if bot.warmup.stopped(bot.conn, A):
            return n
        bot.clock.advance(timedelta(hours=1))
    return None


@pytest.fixture
def seen_public(aired):
    """Two warm-ups of A went out on day 1 and were seen in public. It is 02:00 on day 2."""
    bot, ch = aired
    stock(bot, warmups=14)
    bot.go(day(1))
    run_days(bot)
    bot.go(day(2), "02:00")
    pass_once(bot)
    assert ch.is_day(A, 1, "WW") and bot.warmup.stopped(bot.conn, A) is None
    return bot, ch


def test_a_warmup_that_turns_private_stops_warmups_after_24_hours_of_that_answer(seen_public):
    """Ruling of 2026-12-22: not at once, it may be a slip. After 24 hours the warm-ups stop and the owner is told."""
    bot, ch = seen_public
    bot.youtube.state[ch.live[0].vid] = "private"
    assert look_every_hour(bot, 23) is None and "warm-ups stopped" not in bot.owner_was_told()
    assert look_every_hour(bot, 3) is not None, "24 hours of the same answer are over"
    assert_told_and_stopped(bot)


def test_24_hours_of_private_are_counted_anew_after_the_video_was_public_again(seen_public):
    bot, ch = seen_public
    for answer, hours in (("private", 20), ("public", 2), ("private", 20)):
        bot.youtube.state[ch.live[0].vid] = answer
        assert look_every_hour(bot, hours) is None, f"never 24 hours of that answer in a row, now {answer}"
    assert look_every_hour(bot, 6) is not None
    assert_told_and_stopped(bot)


@pytest.mark.parametrize("answer", ["blocked", "private"])
def test_the_owners_allow_is_not_undone_by_the_video_already_reported(seen_public, answer):
    """"Only the owner lifts it": the video that was reported stays as it is, and that is old news. Another one is not."""
    bot, ch = seen_public
    bot.youtube.state[ch.live[0].vid] = answer
    assert look_every_hour(bot, 26) is not None
    assert_told_and_stopped(bot)
    ch.owner("--allow", A)
    n = (bot.now.date() - day(1)).days + 1
    run_days(bot, 2, restarts=True)
    assert bot.warmup.stopped(bot.conn, A) is None and ch.is_day(A, n, "WW"), f"{ch.days(A)}"
    assert look_every_hour(bot, 30) is None, "the old answer never counts again"
    bot.youtube.state[ch.live[1].vid] = "blocked"
    assert look_every_hour(bot, 2) is not None, "a block that was not reported yet is news"


@pytest.mark.parametrize("trouble", ["lost", "blocked"])
def test_trouble_with_a_paid_post_does_not_touch_the_warmups(tmp_path, marketplace_page, public, trouble):
    """The copyright stop is about warm-ups. A paid clip that is lost or blocked costs its own slot, nothing else."""
    marketplace_page("Submitted")
    with world(tmp_path, real_post=True) as bot:  # one account, so the paid clip is certainly its own
        paid_post_in_trouble(bot, Channel(bot), trouble)


def paid_post_in_trouble(bot, ch, trouble: str) -> None:
    stock(bot, warmups=4)
    paid = bot.add_paid()
    bot.go(day(4), "12:00")
    ch.next[paid], ch.sees_list = (["unclear, on air"], False) if trouble == "lost" else ([], True)
    ch.until_tried(paid)
    if trouble == "blocked":
        bot.youtube.state[ch.live[-1].vid] = "blocked"
    assert ch.days(A) == {4: "WP"}
    stock(bot, paid=6)
    run_days(bot, 3)
    assert ch.tried.count(paid) == 1 and bot.warmup.stopped(bot.conn, A) is None
    assert ch.is_day(A, 5, "WP" if trouble == "blocked" else "W?P?"), f"{ch.days(A)}"
    assert ch.days(A)[6] in ("P", "PP")
    assert_the_channel_is_in_order(bot, ch)


def test_a_hold_and_a_rejected_clip_outlive_a_restart(aired):
    """`--hold` keeps the warm-ups of one account in, `--reject` one clip for good. Paid posts and the others go on."""
    bot, ch = aired
    clips = [bot.add_warmup() for _ in range(3)]
    stock(bot, warmups=4, paid=6)
    stock(bot, warmups=4, account_id=C)
    ch.owner("--reject", clips[0])
    ch.owner("--hold", A, "--reason", "waiting for an answer")
    bot.go(day(4))
    run_days(bot, restarts=True)
    assert ch.days(A) == {4: "P"} and ch.is_day(C, 4, "WP")
    ch.owner("--allow", A)
    run_days(bot, restarts=True)
    assert ch.is_day(A, 5, "WP") and clips[1] in {v.clip for v in ch.live} and clips[0] not in ch.tried


def test_a_broken_render_engine_stops_no_post(made):
    """docs/SELF_IMPROVE.md 4.7: after identical engine faults rendering pauses. What waits goes out all the same."""
    bot, maker = made
    stock(bot, warmups=1, paid=3)
    listed(bot)
    maker.trouble["render"] = ["fails"] * 10_000
    for _ in range(12):
        turn(bot, maker)
        bot.clock.advance(timedelta(minutes=30))
    bot.go(day(4))
    run_days(bot)
    assert bot.kinds() == [W, P]


# ================================================================================================ restart while posting
def assert_nothing_was_lost_or_doubled(bot, ch, first: str, second: str, where) -> None:
    assert_the_channel_is_in_order(bot, ch)
    assert second in {v.clip for v in ch.live}, f"{where}: the account never posted again"
    if first not in {v.clip for v in ch.live}:
        assert bot.conn.execute("SELECT status FROM posts WHERE clip_id=?", (first,)).fetchone()[0] in ("unknown", "lost"), \
            f"{where}: the clip was forgotten without an upload"


@pytest.mark.parametrize("sees_list", [True, False], ids=["found later", "never found"])
@pytest.mark.parametrize("end", ["dies before", "dies at", "dies after"])
def test_a_restart_around_the_publish_click(aired, end, sees_list):
    """Before the click: uploaded again later. At or after it: never again, and it counts as a post of that day."""
    bot, ch = aired
    first, second = bot.add_warmup(), bot.add_warmup()
    ch.next[first], ch.sees_list = [end], sees_list
    bot.go(day(1), "08:40")
    while first not in ch.tried:
        dies(bot, bot.tick, None)
        bot.clock.advance(timedelta(minutes=20))
    run_days(bot, 3)
    assert ch.tried.count(first) == (2 if end == "dies before" else 1)
    assert (first in {v.clip for v in ch.live}) == (end != "dies at")
    assert_nothing_was_lost_or_doubled(bot, ch, first, second, end)


def posting_pass(tmp_path, left: int | None):
    """A bot started at noon of day 1, when the first post is due at once, that dies `left` database steps into it."""
    with world(tmp_path, real_post=True) as bot:
        ch = Channel(bot)
        first, second = bot.add_warmup(), bot.add_warmup()
        bot.go(day(1), "12:00")
        steps = dies(bot, bot.tick, left)
        if left is None:
            assert [v.clip for v in ch.live] == [first], "the pass under test is one that posts"
            return steps
        assert steps == left + 1, "it died where it should"
        bot.clock.advance(timedelta(minutes=20))
        run_days(bot, 3, step=60)
        assert_nothing_was_lost_or_doubled(bot, ch, first, second, f"step {left}")


@pytest.mark.parametrize("part", range(4))
def test_a_restart_at_any_database_step_of_a_post_doubles_nothing(tmp_path, marketplace_page, public, part):
    """The process dies before the 1st, 2nd, ... last database step of the pass that posts, on every connection it uses."""
    marketplace_page("Submitted")
    steps = posting_pass(tmp_path / "count", None)
    assert steps > 20
    for left in range(part, steps, 4):
        posting_pass(tmp_path / f"dies-{left}", left)


def claimed_pass(tmp_path, left: int | None):
    """As posting_pass, but Studio reports a claim on the first warm-up, today and whenever it is uploaded again."""
    with world(tmp_path, [account(), account(C)], real_post=True) as bot:
        ch = Channel(bot)
        first = bot.add_warmup()
        stock(bot, warmups=3, paid=2)
        ch.next[first] = [CLAIM] * 10_000
        bot.go(day(3), "12:00")
        steps = dies(bot, lambda: bot.tick(account_id=A), left)
        if left is None:
            assert ch.tried == [first]
            return steps
        assert steps == left + 1, "it died where it should"
        stock(bot, warmups=2, account_id=C)
        bot.clock.advance(timedelta(minutes=20))
        run_days(bot, 2, step=60)
        assert "W" not in "".join(ch.days(A).values()), f"step {left}: a warm-up went out after a claim: {ch.days(A)}"
        assert "P" in ch.days(A).get(4, ""), f"step {left}: PS6, the paid posts go on: {ch.days(A)}"
        assert_told_and_stopped(bot)


def test_a_restart_soon_after_a_claim_does_not_lose_it(tmp_path, marketplace_page, public):
    """The process dies at every third database step of the pass in which Studio reports the claim."""
    marketplace_page("Submitted")
    steps = claimed_pass(tmp_path / "count", None)
    assert steps > 20
    for left in range(1, steps, 3):
        claimed_pass(tmp_path / f"dies-{left}", left)


# ================================================================================================ the list changes
EDITS = {
    "taken off the list": lambda bot, i: bot.items.remove(i),
    "parked": lambda bot, i: i.update(skip="too weak"),
    "meant for another account": lambda bot, i: i.update(accounts=[C]),
    "permission page removed": lambda bot, i: i.update(permission_url=""),
    "permission quote removed": lambda bot, i: i.update(permission_quote=" "),
    "last day passed": lambda bot, i: i.update(post_by=str(day(0))),
    "another moment": lambda bot, i: i.update(start=600, end=630),
    "another video": lambda bot, i: i.update(url=video_url("different")),
}
HARMLESS = {
    "another item in front": lambda bot, i: bot.items.insert(0, {**i, "url": video_url("infront"), "skip": "later"}),
    "a new reason": lambda bot, i: i.update(why="more replay value than any other"),
    "last day is today": lambda bot, i: i.update(post_by=str(day(1))),
    "one more account": lambda bot, i: i.update(accounts=[A, C]),
    "a broken item beside it": lambda bot, i: bot.items.append({"person": "", "url": 7}),
}


def waiting_clip(bot, maker) -> dict:
    item = listed(bot, url=V, moment=(300, 330))
    assert maker.keep_trying(hours=6) == 1
    return item


@pytest.mark.parametrize("edit", EDITS)
def test_a_waiting_clip_whose_item_is_no_longer_approved_stays_in(made, edit):
    """The list is reread on every use. A clip that waits goes out only while the list still approves it, and once the
    owner takes the edit back it goes out after all."""
    bot, maker = made
    item = waiting_clip(bot, maker)
    before = json.dumps(bot.items)
    EDITS[edit](bot, item)
    bot._write_list()
    run_days(bot)
    assert bot.posts() == [], f"posted although the item was {edit}"
    assert NO_WARMUP.search(bot.plan()["reason"].lower()), "PS6: the plan says why the slot is empty"
    bot.items[:] = json.loads(before)
    bot._write_list()
    run_days(bot)
    assert bot.kinds(A) == [W]


@pytest.mark.parametrize("edit", HARMLESS)
def test_an_edit_that_leaves_the_approval_alone_holds_nothing_back(made, edit):
    bot, maker = made
    item = waiting_clip(bot, maker)
    HARMLESS[edit](bot, item)
    bot._write_list()
    run_days(bot)
    assert bot.kinds(A) == [W]


@pytest.mark.parametrize("content", [None, "", "- person: [unclosed\n  url: {", "just a sentence"],
                         ids=["missing", "empty", "not readable", "no list"])
def test_a_damaged_list_posts_nothing_and_costs_nothing(made, content):
    """While the list cannot be read nothing is approved, paid posts go on, and nothing is thrown away meanwhile."""
    bot, maker = made
    waiting_clip(bot, maker)
    stock(bot, paid=6)
    path = bot.home / "warmup_sources.yaml"
    path.unlink() if content is None else path.write_text(content)
    bot.go(day(4))
    run_days(bot)
    assert bot.kinds(A) == [P]
    bot._write_list()
    run_days(bot)
    assert sorted(bot.kinds(A, day(5))) == [P, W]


def test_an_item_parked_while_it_is_being_made_is_not_posted(made):
    bot, maker = made
    item = listed(bot, url=V, moment=(300, 330))
    engine = maker._engine

    def parked_meanwhile(*a):
        item["skip"] = "the owner changed their mind"
        bot._write_list()
        return engine(*a)

    from autoclip import clip
    bot.mp.setattr(clip, "_run_pipeline", parked_meanwhile)
    turn(bot, maker)
    assert maker.runs["render"] == 1
    run_days(bot)
    assert bot.posts() == []


def test_waiting_clips_follow_the_new_order_of_the_list(made):
    bot, maker = made
    for _ in range(3):
        listed(bot)
    assert maker.keep_trying(hours=12, want=3) == 3
    bot.items.reverse()
    bot._write_list()
    run_days(bot, 2)
    went = [bot.conn.execute("SELECT source_url FROM warmups WHERE clip_id=?", (p["clip"],)).fetchone()[0][-11:]
            for p in bot.posts(A)]
    assert went == [i["url"][-11:] for i in bot.items]


# ================================================================================================ the loop does it itself
def test_the_loop_makes_warmups_and_notices_a_block_on_its_own(tmp_path, monkeypatch):
    """The same through `loop.heavy_job` and `loop.tick`: a broken first try, a clip, a post, a block, no more warm-ups."""
    from autoclip import clip

    real_run = clip.run
    with world(tmp_path, [account()], real_post=True) as bot:
        maker, ch = Maker(bot), Channel(bot)
        neutralize_stages(bot.mp)
        bot.mp.setattr(clip, "run", real_run)
        for _ in range(6):
            listed(bot)
        maker.trouble["cut"] = ["fails"]
        state = bot.loop.State()

        def ticks(hours):
            until = bot.now + timedelta(hours=hours)
            while bot.now < until:
                bot.loop.tick(bot.conn, bot.cfg, state, wait_heavy=True, now=bot.now, check_updates=False)
                bot.clock.advance(timedelta(minutes=20))

        ticks(24)
        assert len(ch.live) == 2 and ready_count(bot) >= 2, "two posts on day 1, and 2 days of stock"
        bot.youtube.state[ch.live[0].vid] = "blocked"
        ticks(24)
        assert bot.warmup.stopped(bot.conn, A) and len(ch.live) <= 3
        out = len(ch.live)
        ticks(24)
        assert len(ch.live) == out
