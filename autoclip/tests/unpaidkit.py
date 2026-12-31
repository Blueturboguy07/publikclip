"""A small posting world for the rules UC, HC, SC and CL (docs/INVARIANTS.md, last section).

The bot's own code runs from the stages (post_stage, recheck_stage, submit_stage) down to `post.post()` and
`submit.submit()`. Only the outside is fake, and it is fake at the outermost seam there is:

* `Site` stands in for Instagram and YouTube. It replaces the two upload drivers and the two profile readers, so a test
  sees the text that would be TYPED, after every layer of the bot had its chance to change it. It can fail before the
  share click, lose sight of the outcome after it, or cut the power at either moment.
* a power cut (`Crash`) copies the database as it is on disk at that instant; `World.restart()` goes on from that copy,
  so nothing an `except` or `finally` wrote while the exception travelled up survives.
* `Desk` stands in for the marketplaces' submit call.
* the clock is loopclock.FakeClock, moved in steps by `World.run`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import random
import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import seed_ready_clip

START = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
LICENCE = "Footage: Open Table by Rae Holt, CC BY 4.0, https://example.org/open-table"
TAGS = ["#cooking", "#knifeskills", "#kitchen"]
CHANNELS = {"yt1": "UC" + "a" * 22, "yt2": "UC" + "b" * 22}
FAR = "2030-06-30T00:00:00+00:00"

HOOK_LAYER = {"type": "text_info", "role": "hook_overlay", "start_s": 0.0, "end_s": 2.4, "text": "Watch the knife hand",
              "adds_info": False}
CARD = {"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Rae Holt has cooked for thirty years.", "adds_info": True}
HIDDEN_CARD = {**CARD, "start_s": 0.0, "end_s": 2.5}
STORY = {"type": "storyline", "start_s": 9.0, "end_s": 14.0, "text": "Two moments joined.", "adds_info": True}
VISIBLE = [HOOK_LAYER, CARD]

_WORDS = ("amber birch cobalt daisy ember fjord garnet hazel indigo jasper kelp lemon maple nectar olive pepper quartz "
          "raven saffron thistle umber velvet walnut yarrow zephyr anchor basil copper dune elder").split()


def distinct_line(n: int) -> str:
    """A first line that shares almost no word with the line of another number (hooks must not repeat)."""
    r = random.Random(f"line{n}")
    return " ".join(w.capitalize() if i == 0 else w for i, w in enumerate(r.sample(_WORDS, 6))) + f" take{n}"


def phash_of(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def flip(phash: str, bits: int) -> str:
    """The hash with its lowest `bits` bits flipped."""
    return f"{int(phash, 16) ^ ((1 << bits) - 1):016x}"


class Crash(BaseException):
    """The machine loses power here."""


class Site:
    """Instagram and YouTube as the bot meets them. `script[account]` lists what the next uploads do, then `default`:

    ok            the video goes live and the bot sees it
    fail          a step fails before the share click (nothing is live)
    unknown_live  the video goes live but the bot loses sight of it
    unknown_dead  the share click did nothing and the bot cannot tell
    crash_before  power cut before the share click
    crash_after   power cut after the share click, the video is live
    challenge     the site shows a challenge before the share click
    """

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.attempts: list[dict] = []
        self.live: list[dict] = []
        self.looked_for: list[dict] = []
        self.script: dict[str, list[str]] = {}
        self.default = "ok"
        self.readable = True  # False: the profile read shows nothing
        self.public = True
        self.on_crash = lambda: None
        self.on_upload = lambda rec: None
        self._n = 0

    # ---- drivers -------------------------------------------------------------------------------
    def _upload(self, page, video, text, title, mark_unknown):
        from autoclip.post import browser as B

        account = page.account
        queue = self.script.get(account) or []
        what = queue.pop(0) if queue else self.default
        rec = dict(at=self.clock.now(), account=account, platform=page.platform, path=str(video),
                   sha=hashlib.sha256(Path(video).read_bytes()).hexdigest(), text=text, title=title, outcome=what)
        self.attempts.append(rec)
        self.on_upload(rec)
        if what == "fail":
            raise B.StepError("the Create button did not open")
        if what == "challenge":
            raise B.BlockedError("challenge", "confirm it is you")
        if what == "crash_before":
            self.on_crash()
            raise Crash(what)
        mark_unknown()
        if what != "unknown_dead":
            self._n += 1
            rec["code"] = f"LIVE{self._n:04d}xyz"
            self.live.append(rec)
        if what == "crash_after":
            self.on_crash()
            raise Crash(what)
        if what.startswith("unknown"):
            raise B.ShareUnknown("no confirmation seen")
        url = f"https://www.instagram.com/reel/{rec['code']}/" if page.platform == "instagram" \
            else f"https://www.youtube.com/shorts/{rec['code']}"
        return B.Outcome(post_url=url, post_id=rec["code"], notes=[])

    def upload_reel(self, ctx, page, *, video, caption, mark_unknown, **_k):
        return self._upload(page, video, caption, None, mark_unknown)

    def upload_short(self, ctx, page, *, video, title, description, mark_unknown, **_k):
        return self._upload(page, video, description, title, mark_unknown)

    def _find(self, page, field, wanted):
        self.looked_for.append(dict(account=page.account, field=field, wanted=wanted, at=self.clock.now()))
        if not self.readable:
            return None
        hits = [r for r in self.live if r["account"] == page.account and r[field] == wanted]
        return hits[-1]["code"] if hits else None

    def find_reel(self, ctx, page, *, caption, **_k):
        return self._find(page, "text", caption)

    def find_short(self, ctx, page, *, title, **_k):
        return self._find(page, "title", title)

    # ---- install -------------------------------------------------------------------------------
    def install(self, monkeypatch, platform_of) -> "Site":
        import autoclip.post as postmod
        from autoclip.post import browser as B
        from autoclip.post import instagram, youtube

        @contextlib.contextmanager
        def open_profile(profile_dir, **_k):
            acc = Path(profile_dir).name
            page = SimpleNamespace(account=acc, platform=platform_of(acc), url="", goto=lambda *a, **k: None,
                                   wait_for_timeout=lambda *_a: None)
            yield SimpleNamespace(), page

        monkeypatch.setattr(B, "open_profile", open_profile)
        monkeypatch.setattr(B, "browser_locks", lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(B, "ensure_clear", lambda *a, **k: None)
        monkeypatch.setattr(instagram, "upload_reel", self.upload_reel)
        monkeypatch.setattr(instagram, "find_recent_post", self.find_reel)
        monkeypatch.setattr(youtube, "upload_short", self.upload_short)
        monkeypatch.setattr(youtube, "find_recent_post", self.find_short)
        monkeypatch.setattr(youtube, "check_short", lambda *_a, **_k: True)
        monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (self.public, "" if self.public else "not yet"))
        monkeypatch.setattr(postmod, "public_check", lambda *_a, **_k: self.public)
        return self


class Desk:
    """The marketplaces' submit call: takes everything it is given and writes the row the real one writes."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[dict] = []

    def __call__(self, conn, cfg, post_id, campaign_id):
        from autoclip import db

        self.calls.append(dict(post_id=int(post_id), campaign=campaign_id, at=self.clock.now()))
        return db.insert_submission(conn, post_id=post_id, campaign_id=campaign_id, status="submitted",
                                    marketplace_ref=f"mk-{post_id}", submitted_at=self.clock.now().isoformat())


def account(id: str, platform: str, *, days_old: int = 30, start: datetime = START, **over) -> dict:
    created = (start - timedelta(days=days_old)).replace(hour=0, minute=0, second=0, microsecond=0)
    a = {"id": id, "platform": platform, "niche": "podcasts", "created_at": iso(created), "handle": f"{id}.clips"}
    if platform == "youtube":
        a["channel_id"] = CHANNELS.get(id, "UC" + "c" * 22)
    a.update(over)
    return a


THREE = [("ig1", "instagram"), ("ig2", "instagram"), ("yt1", "youtube")]


@dataclass
class Made:
    id: str
    account: str | None
    sha: str
    path: Path
    caption: str
    tags: list[str]
    licence: str


class World:
    def __init__(self, make_env, monkeypatch, tmp_path: Path, accounts=None, *, name: str = "home", start: datetime = START,
                 fake_desk: bool = True) -> None:
        self.accounts = accounts or [account(i, p, start=start) for i, p in THREE]
        self.platforms = {a["id"]: a["platform"] for a in self.accounts}
        self.clock = FakeClock(start).install(monkeypatch)
        monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)
        # The day plan and the jitter are drawn from the system's randomness: fixed here, so a run can be repeated.
        monkeypatch.setattr(random, "SystemRandom", lambda *_a: random.Random(20261222))
        self.env = make_env(self.accounts, home_name=name)
        self.dir = Path(tmp_path) / f"files-{name}"
        self.dir.mkdir(exist_ok=True)
        self.site = Site(self.clock).install(monkeypatch, self.platforms.__getitem__)
        self.site.on_crash = self._snapshot
        self.desk = Desk(self.clock)
        if fake_desk:
            import autoclip.submit as submod

            monkeypatch.setattr(submod, "submit", self.desk)
        self._saved: Path | None = None
        self.names: dict[str, str] = {}  # sha256 -> clip id
        self.unpaid: dict[str, Made] = {}
        self._n = 0
        self._camps: set[str] = set()

    # ---- short names ---------------------------------------------------------------------------
    @property
    def conn(self):
        return self.env.conn

    @property
    def cfg(self):
        return self.env.cfg

    @property
    def now(self) -> datetime:
        return self.clock.now()

    def rows(self, sql, params=()):
        return self.env.rows(sql, params)

    # ---- content -------------------------------------------------------------------------------
    def file(self, name: str, content: bytes | None = None) -> Path:
        p = self.dir / f"{name}.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + (content if content is not None else name.encode() * 40))
        return p

    def caption(self, first: str | None = None, licence: str = LICENCE) -> str:
        self._n += 1
        return f"{first or distinct_line(self._n)}\n\nWatch how slow the first cut is.\n{licence}"

    def add_unpaid(self, cid: str, acct: str, *, caption: str | None = None, tags=None, title: str | None = None,
                   layers=None, before_paid: bool = False, licence: str = LICENCE, content: bytes | None = None,
                   phash: str | None = None, sha: str | None = None, duration_s: float = 24.0) -> Made:
        from autoclip import unpaid

        path = self.file(f"in-{cid}", content)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        caption = self.caption() if caption is None else caption
        tags = list(TAGS if tags is None else tags)
        rec = unpaid.add(self.conn, self.cfg, cid, path, acct, caption, tags,
                         title if title is not None else caption.split("\n", 1)[0][:69],
                         sha256=sha or digest, licence=licence, layers=[dict(x) for x in (VISIBLE if layers is None else layers)],
                         duration_s=duration_s, phash=phash_of(cid) if phash is None else phash, before_paid=before_paid)
        made = Made(cid, acct, digest, Path(rec.path), caption, tags, licence)
        self.names[digest] = cid
        self.unpaid[cid] = made
        return made

    def campaign(self, cid: str, platform: str, *, source: str = "contentrewards", status: str = "joined", **over) -> str:
        from autoclip import db

        if cid not in self._camps:
            self._camps.add(cid)
            kw = dict(id=cid, source=source, url=f"https://www.{source}.example/c/{cid}", title="Clip the Daily Podcast",
                      platforms=[platform], cpm_by_platform={platform: 3.0}, ends_at=FAR, required_tags=["#acme"],
                      required_mentions=["@acmepod"])
            kw.update(over)
            db.save_campaign(self.conn, make_campaign(**kw), status=status)
            self.env.seed._campaigns.add(cid)
        return cid

    def add_paid(self, name: str, platform: str = "instagram", *, score: float = 80.0, campaign: str | None = None,
                 hook: str | None = None, phash: str | None = None, layers=None, **camp) -> str:
        cid = self.campaign(campaign or f"cr-{platform}", platform, **camp)
        path = self.file(f"paid-{name}")
        self._n += 1
        clip_id = str(seed_ready_clip(self.env, campaign_id=cid, path=path, platform=platform,
                                      hook=hook or distinct_line(1000 + self._n)))
        payload = json.loads(self.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
        payload.update(id=clip_id, score=float(score), phash=phash or phash_of(f"paid-{name}"))
        self.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
        self.conn.commit()
        if layers is not None:
            path.with_suffix(".evidence.json").write_text(json.dumps({"layers": layers}), encoding="utf-8")
        self.names[hashlib.sha256(path.read_bytes()).hexdigest()] = clip_id
        return clip_id

    def already_posted(self, acct: str, *, days_ago: float = 3, hook: str | None = None, phash: str | None = None,
                       status: str = "published") -> str:
        """A paid clip this account posted some days ago."""
        platform = self.platforms[acct]
        self._n += 1
        cid = self.add_paid(f"old{self._n}", platform, hook=hook, phash=phash)
        path = self.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
        self.env.seed.post(acct, self.now - timedelta(days=days_ago), platform=platform, campaign_id=f"cr-{platform}",
                           key=f"old-{acct}-{cid}", video_path=path, status=status)
        self.env.seed.submission(self.rows("SELECT id FROM posts WHERE clip_id=?", (cid,))[0][0], f"cr-{platform}")
        self.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
        self.conn.commit()
        return cid

    # ---- time ----------------------------------------------------------------------------------
    def tick(self, stages=("recheck", "post", "submit")) -> None:
        from autoclip import loop

        for s in stages:
            getattr(loop, f"{s}_stage")(self.conn, self.cfg, self.now)

    def run(self, hours: float, step_min: float = 20, *, each=None, stages=("recheck", "post", "submit")) -> None:
        """Move the clock in steps; at each step one pass of the stages. A power cut restarts the bot."""
        end = self.now + timedelta(hours=hours)
        while self.now <= end:
            try:
                self.tick(stages)
            except Crash:
                self.restart()
            if each:
                each()
            self.clock.advance(timedelta(minutes=step_min))

    # ---- power cut -----------------------------------------------------------------------------
    def _snapshot(self) -> None:
        self._saved = self.env.home / "at-crash.db"
        self._saved.unlink(missing_ok=True)
        src, dst = sqlite3.connect(str(self.cfg.db_path)), sqlite3.connect(str(self._saved))
        src.backup(dst)
        src.close()
        dst.close()

    def restart(self) -> None:
        """Start the bot again: a new connection, from the database as it was when the power went (if it did), and the
        clean-up the loop does for clips that were left half posted."""
        from autoclip import db

        self.conn.close()
        if self._saved is not None:
            for suffix in ("", "-wal", "-shm"):
                Path(str(self.cfg.db_path) + suffix).unlink(missing_ok=True)
            shutil.move(str(self._saved), str(self.cfg.db_path))
            self._saved = None
        self.env.conn = self.env.seed.conn = db.connect(self.cfg)

    def recover(self) -> None:
        from autoclip import loop

        loop.recover_orphaned_posting_clips(self.conn, self.cfg, self.now)

    # ---- what happened -------------------------------------------------------------------------
    def tries(self, cid: str) -> list[dict]:
        return [a for a in self.site.attempts if self.names.get(a["sha"]) == cid]

    def live(self, cid: str) -> list[dict]:
        return [a for a in self.site.live if self.names.get(a["sha"]) == cid]

    def order(self, acct: str | None = None) -> list[str]:
        """Clip ids in the order they went live (on one account)."""
        return [self.names.get(a["sha"], "?") for a in self.site.live if acct in (None, a["account"])]

    def post_ids(self, cid: str) -> list[int]:
        return [r[0] for r in self.rows("SELECT id FROM posts WHERE clip_id=?", (cid,))]

    def block_account(self, acct: str, when: datetime | None = None, kind: str = "challenge") -> None:
        self.env.seed.event(acct, when or self.now, kind)

    def mute(self, lane: str) -> None:
        from selfimprovekit import insert_signature, set_status

        insert_signature(self.conn, "ab12cd34ef56", lane=lane, last_seen=self.now)
        set_status(self.conn, "ab12cd34ef56", "muted", muted_at=iso(self.now))

    def unmute(self) -> None:
        from selfimprovekit import set_status

        set_status(self.conn, "ab12cd34ef56", "open")


def hashtags_that_go_out(stored: list[str]) -> list[str]:
    """UC1 (ruling of 2026-12-22): the stored hashtags without banned ones and without repeats, in their order."""
    from autoclip.config import BANNED_HASHTAGS

    out: list[str] = []
    for t in stored:
        if t.lower() not in {b.lower() for b in BANNED_HASHTAGS} and t.lower() not in {o.lower() for o in out}:
            out.append(t)
    return out


def posted_as_stored(made: Made, rec: dict) -> str | None:
    """None when the typed text is the stored caption followed by the hashtags that may go out, else what is wrong."""
    text = rec["text"]
    if not text.startswith(made.caption):
        return f"the caption was changed:\n  stored {made.caption!r}\n  typed  {text!r}"
    rest = text[len(made.caption):]
    if rest.split() != hashtags_that_go_out(made.tags):
        return f"wrong hashtags: stored {made.tags}, typed {rest.split()}"
    if made.licence not in text:
        return "the licence line is missing"
    return None
