"""One small world for the posting schedule tests (PS4 to PS9): a bot, its accounts and its stock, on a fake clock.

Seams, all public (INTERFACES.md, the docstrings of the modules, docs/INVARIANTS.md section PS):
  * the bot is `autoclip.loop.post_stage`, `submit_stage` and `plan_posts`, called tick after tick with the clock's now;
  * the upload is a fake `autoclip.post.post` (loopkit.PostSpy), or, with `real_post=True`, the real post() with only
    `autoclip.post.youtube.upload_short` replaced;
  * stock is rows in `clips`, `sources` and `warmups` plus the reviewed list file `warmup_sources.yaml`;
  * the logged-out look at YouTube is answered at the HTTP transport (`FakeYouTube`), the channel lookup by a fake
    `yt_dlp` module. Nothing leaves the machine.

Every world has its own temporary AUTOCLIP_HOME, PUBLIKCLIP_HOME and PUBLIKCLIP_REPO.
"""
from __future__ import annotations

import json
import random
import re
import sys
import time
import types
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import install_accepting_campaign_status, make_campaign
from loopclock import FakeClock
from loopkit import PostSpy, _patch_everywhere

UTC = timezone.utc
_REAL_SLEEP = time.sleep
START = date(2026, 12, 22)  # day 1 of yt_extra2 and yt_pebblo
GAP = timedelta(minutes=180)
A = "yt_extra2"

POLICY = ("https://example.com/clipping-policy", "You may cut clips from our videos and post them on your own channel.")
PROGRAMME = ("https://example.com/clipping-programme", "Our clipping programme is open to everyone, clip any episode.")
CREATIVE_COMMONS = ("https://creativecommons.org/licenses/by/3.0/", "Creative Commons Attribution licence (reuse allowed)")


def day(n: int) -> date:
    """Calendar date of schedule day n (day 1 is schedule_start)."""
    return START + timedelta(days=n - 1)


def account(id: str = A, **over) -> dict:
    """An entry of accounts.yaml. YouTube accounts name their channel: without a channel_id every upload is refused."""
    base = {"id": id, "platform": "youtube", "niche": "podcasts", "created_at": "2026-12-20",
            "schedule_start": START.isoformat(), "active_hours": "09:00-21:00"}
    base.update(over)
    if base["platform"] == "youtube":
        base.setdefault("channel_id", "UC" + (re.sub(r"\W", "", id) + "0" * 22)[:22])
    return {k: v for k, v in base.items() if v is not None}


def video_url(video: str) -> str:
    """A real looking watch url: the id has the 11 characters YouTube uses."""
    return "https://www.youtube.com/watch?v=" + (video + "00000000000")[:11]


class FakeUpload(PostSpy):
    """The upload. Publishes at the clock's now unless `during` (a callback run while the upload is open) says more."""

    during = None

    def _fresh_published(self, args):
        if self.during is not None:
            self.during(args)
        result = super()._fresh_published(args)
        n = len(self.calls)
        if args["platform"] == "youtube":
            result.post_id = f"upload{n:05d}"
            result.post_url = f"https://www.youtube.com/shorts/{result.post_id}"
        return result


class FakeYouTube:
    """youtube.com for a visitor who is not signed in. `state[video id]`: public (default), blocked or down."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}
        self.asked: list[str] = []

    def handle(self, _transport, request):
        import httpx

        url = str(request.url)
        self.asked.append(url)
        found = re.search(r"(?:v%3D|v=|shorts/|shorts%2F|embed/|vi/)([\w-]{11})", url)
        state = self.state.get(found.group(1) if found else "", "public")
        if state == "down":
            return httpx.Response(503, text="try again later", request=request)
        if "oembed" in url:
            if state == "public":
                return httpx.Response(200, json={"title": "a clip", "author_name": "a channel"}, request=request)
            return httpx.Response(404, text="Not Found", request=request)
        play = ({"status": "OK", "playableInEmbed": True} if state == "public" else
                {"status": "ERROR", "reason": "Video unavailable",
                 "messages": ["This video is no longer available due to a copyright claim"]})
        details = {"videoId": found.group(1), "title": "a clip", "isPrivate": False} if found and state == "public" else {}
        body = json.dumps({"playabilityStatus": play, "videoDetails": details}, separators=(",", ":"))
        return httpx.Response(200, text=f"<html><script>var ytInitialPlayerResponse = {body};</script></html>",
                              request=request)


class Bot:
    def __init__(self, tmp: Path, mp: pytest.MonkeyPatch, accounts, tz: str = "UTC", real_post: bool = False) -> None:
        import httpx

        from autoclip import config, db, loop, submit, warmup
        import autoclip.post as postmod

        self.tmp, self.mp, self.db, self.loop, self.warmup, self.submit = tmp, mp, db, loop, warmup, submit
        self.tz = ZoneInfo(tz)
        self.home = tmp / "autoclip-home"
        self.home.mkdir(parents=True)
        mp.setenv("AUTOCLIP_HOME", str(self.home))
        mp.setenv("PUBLIKCLIP_HOME", str(tmp / "publikclip-home"))
        mp.setenv("PUBLIKCLIP_REPO", str(tmp / "publikclip-repo"))
        mp.delenv("AUTOCLIP_DATA", raising=False)
        (self.home / "accounts.yaml").write_text(json.dumps({"settings": {"timezone": tz}, "accounts": list(accounts)}))
        self.items: list[dict] = []
        self._write_list()
        self.cfg = config.load()
        assert Path(self.cfg.home) == self.home, "the test must never touch a real home folder"
        self.conn = db.connect(self.cfg)
        self.channels: dict[str, str] = {}
        self._install_yt_dlp()
        self.youtube = FakeYouTube()
        mp.setattr(httpx.HTTPTransport, "handle_request", lambda tr, request: self.youtube.handle(tr, request))
        if time.sleep is _REAL_SLEEP:  # the marketplace_page fixture brings its own virtual sleep
            mp.setattr(time, "sleep", lambda *_a, **_k: None)
        self.clock = FakeClock(datetime.combine(START, datetime.min.time(), self.tz).astimezone(UTC)).install(mp)
        self.upload = FakeUpload(postmod.post)
        if not real_post:
            _patch_everywhere(mp, postmod.post, self.upload)
        self._n = 0
        self._campaigns: set[str] = set()
        self._said: dict[tuple[str, date], list[str]] = {}

    # ------------------------------------------------------------------------------------------------ time
    def when(self, d: date, hhmm: str = "00:00") -> datetime:
        h, m = map(int, hhmm.split(":"))
        return datetime(d.year, d.month, d.day, h, m, tzinfo=self.tz).astimezone(UTC)

    def go(self, d: date, hhmm: str = "00:00") -> None:
        self.clock.set(self.when(d, hhmm))

    @property
    def now(self) -> datetime:
        return self.clock.now()

    # ------------------------------------------------------------------------------------------------ stock
    def _install_yt_dlp(self) -> None:
        bot = self

        class YoutubeDL:
            def __init__(self, *_a, **_k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def extract_info(self, url, *_a, **_k):
                name = bot.channels.get(url)
                if name is None:
                    raise OSError("network is blocked in the autoclip test suite")
                return {"channel": name, "uploader": name, "webpage_url": url}

        mod = types.ModuleType("yt_dlp")
        mod.YoutubeDL = YoutubeDL
        self.mp.setitem(sys.modules, "yt_dlp", mod)

    def _write_list(self) -> None:
        (self.home / "warmup_sources.yaml").write_text(json.dumps(self.items))  # JSON is valid YAML

    def list_item(self, person="Joe Rogan", accounts=(A,), url=None, moment=(100, 130), evidence=POLICY, title=None) -> dict:
        self._n += 1
        item = {"person": person, "accounts": list(accounts), "url": url or video_url(f"src{self._n:05d}"),
                "start": moment[0], "end": moment[1], "permission_url": evidence[0], "permission_quote": evidence[1],
                "why": "a famous moment", "title": title or f"The story nobody expected part {self._n}"}
        self.items.append(item)
        self._write_list()
        return item

    def channel_is(self, url: str, name: str) -> None:
        """The channel lookup of this video now works, and the bot has done it."""
        self.channels[url] = name
        self.warmup.note_channel(self.conn, url)

    def _clip(self, cid: str, campaign_id: str, platform: str, segments, phash: str, footage: str = "") -> None:
        from autoclip.types import ClipRecord, Source

        path = self.tmp / f"{cid}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode() * 64)
        self.db.save_source(self.conn, Source(campaign_id, footage or str(path) + ".src", f"sha-{cid}"))
        self.db.save_clip(self.conn, ClipRecord(
            id=cid, campaign_id=campaign_id, source_sha256=f"sha-{cid}", path=str(path), duration_s=30.0, score=80.0,
            best_platform=platform, originality=["context_card"], caption_preset="bold", card_style="a", phash=phash,
            caption_text=f"{cid}one {cid}two {cid}three {cid}four", title=f"{cid}one {cid}two {cid}three",
            hashtags=["#podcast", "#startup", "#founder"],
            segments=[{"start": float(s), "end": float(e)} for s, e in segments]))

    def add_warmup(self, account_id: str = A, *, person="Joe Rogan", url=None, moment=(100, 130), evidence=POLICY,
                   platform="youtube", campaign_id="", phash="", listed=True) -> str:
        """A rendered warm-up: its list entry, its clip and its permission record."""
        self._n += 1
        cid = f"w{self._n:03d}"
        url = video_url(f"vid{self._n:05d}") if url is None else url
        if listed:
            from autoclip.sourceage import video_id

            same = [i for i in self.items if (video_id(i["url"]), i["start"], i["end"]) == (video_id(url), *moment)]
            if same and url:  # the list has one item per moment, with every account that may post it
                same[0]["accounts"] = sorted({*same[0]["accounts"], account_id})
                self._write_list()
            else:
                self.list_item(person, (account_id,), url, moment, evidence)
            for item in self.warmup.load_items(self.cfg, self.now)[0]:  # the lane stores the link as the list reader gives it
                if video_id(item.url) == video_id(url) and (item.start, item.end) == tuple(moment):
                    url = item.url
        self._clip(cid, campaign_id, platform, [moment], phash)
        self.conn.execute(
            "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, permission_url, "
            "permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, account_id, f"item-{cid}", person, url, json.dumps([list(moment)]), evidence[0], evidence[1],
             "a famous moment", self.now.isoformat()))
        self.conn.commit()
        return cid

    def campaign(self, cid: str = "cr-1", **over):
        if cid not in self._campaigns:
            self._campaigns.add(cid)
            base = dict(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=f"Clip the Daily Podcast {cid}",
                        platforms=["youtube", "instagram"], cpm_by_platform={"youtube": 3.0, "instagram": 3.0},
                        ends_at="2027-06-01T00:00:00+00:00")
            self.db.save_campaign(self.conn, make_campaign(**{**base, **over}), "picked")
        return cid

    def add_paid(self, campaign_id: str | None = "cr-1", *, platform="youtube", moment=(0, 30), phash="", url="") -> str:
        """A rendered campaign clip. `url`: the YouTube video its footage came from (fetch names the file after it)."""
        self._n += 1
        cid = f"p{self._n:03d}"
        footage = str(self.home / "sources" / str(campaign_id) / f"youtube_{url[-11:]}.mp4") if url else ""
        if campaign_id:
            self.campaign(campaign_id)
        self._clip(cid, campaign_id or "", platform, [moment], phash, footage)
        return cid

    def already_posted(self, clip_id: str, account_id: str, when: datetime, status: str = "published") -> int:
        """A post the bot made earlier."""
        live = status in ("published", "lost")
        platform = next(a.platform for a in self.cfg.accounts if a.id == account_id)
        cur = self.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (clip_id, account_id, platform, f"{clip_id}:{account_id}", status,
             f"https://www.youtube.com/shorts/early-{clip_id:_<5}"[:42] if status == "published" else None,
             None, int(status == "published"), int(status == "published"), when.isoformat()))
        if live:
            self.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        self.conn.commit()
        return cur.lastrowid

    # ------------------------------------------------------------------------------------------------ safety
    def stop(self, account_id: str, when: datetime, kind: str = "action_block") -> None:
        self.db.record_event(self.conn, account_id, kind, "seen by the test", ts=when)

    def resume(self, account_id: str, when: datetime, full: bool = False) -> None:
        """The owner lifts a stop. `full` skips the half volume that follows, which only a login stop allows."""
        self.db.record_event(self.conn, account_id, "resumed", self.db.FULL_VOLUME_RESUME if full else "", ts=when)

    def half_volume(self, account_id: str, when: datetime) -> None:
        """A stop that the owner lifted at `when`: half volume starts there."""
        self.stop(account_id, when - timedelta(minutes=1))
        self.resume(account_id, when)

    # ------------------------------------------------------------------------------------------------ the bot at work
    def tick(self, submit: bool = False, account_id: str | None = None) -> list[dict]:
        out = self.loop.post_stage(self.conn, self.cfg, now=self.now, account_id=account_id)
        if submit:
            self.loop.submit_stage(self.conn, self.cfg, now=self.now)
        return out

    def play(self, until: datetime, step: int = 5, submit: bool = False) -> "Bot":
        """Try every `step` minutes from now up to, not including, `until`."""
        while self.now < until:
            self.tick(submit)
            evening = self.now.astimezone(self.tz).hour >= 17  # the last slot of a day may be open for a few minutes only
            if self.now.minute % (10 if evening else 60) < step:
                self._read_plan()
            self.clock.advance(timedelta(minutes=step))
        return self

    def play_day(self, d: date, step: int = 5, submit: bool = False) -> "Bot":
        self.go(d)
        return self.play(self.when(d + timedelta(days=1)), step, submit)

    # ------------------------------------------------------------------------------------------------ what happened
    def posts(self, account_id: str | None = None, d: date | None = None) -> list[dict]:
        """Posts that went out, oldest first: account, clip, kind, campaign, at."""
        rows = self.conn.execute(
            "SELECT p.id, p.account_id, p.clip_id, p.posted_at, p.post_url, c.campaign_id, "
            "EXISTS(SELECT 1 FROM warmups w WHERE w.clip_id = p.clip_id) AS warm "
            "FROM posts p JOIN clips c ON c.id = p.clip_id WHERE p.status IN ('published','unknown','lost') "
            "ORDER BY p.posted_at").fetchall()
        out = [dict(id=r["id"], account=r["account_id"], clip=r["clip_id"], url=r["post_url"],
                    campaign=r["campaign_id"], kind="warmup" if r["warm"] else "paid",
                    at=datetime.fromisoformat(r["posted_at"]).astimezone(self.tz)) for r in rows]
        return [p for p in out if account_id in (None, p["account"]) and d in (None, p["at"].date())]

    def kinds(self, account_id: str = A, d: date | None = None) -> list[str]:
        return [p["kind"] for p in self.posts(account_id, d)]

    def plan(self, account_id: str = A) -> dict:
        (row,) = [r for r in self.loop.plan_posts(self.conn, self.cfg, self.now) if r["account"] == account_id]
        return row

    def _read_plan(self) -> None:
        today = self.now.astimezone(self.tz).date()
        for row in self.loop.plan_posts(self.conn, self.cfg, self.now):
            self._said.setdefault((row["account"], today), []).append(row["reason"].lower())

    def reasons(self, d: date, account_id: str = A) -> str:
        """What the account's post plan said on day d, read once an hour, and every 10 minutes from 17:00 on. Lower case."""
        return "\n".join(dict.fromkeys(self._said.get((account_id, d), [])))

    def submissions(self) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute("SELECT post_id, campaign_id, status FROM submissions ORDER BY post_id")]

    def owner_was_told(self) -> str:
        """The owner's list of things that need a human."""
        f = self.home / "logs" / "needs-you.md"
        return f.read_text(encoding="utf-8").lower() if f.exists() else ""


@contextmanager
def world(tmp: Path, accounts=None, seed: int = 0, **k):
    """A bot of its own, for tests that need several (generated inputs). Undoes every patch at the end."""
    random.seed(seed)
    mp = pytest.MonkeyPatch()
    bot = None
    try:
        bot = Bot(tmp, mp, accounts or [account()], **k)
        install_accepting_campaign_status(mp)
        yield bot
    finally:
        if bot is not None:
            bot.conn.close()
        mp.undo()
