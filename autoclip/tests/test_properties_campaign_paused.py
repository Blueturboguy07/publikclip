"""Property tests PZ1 to PZ7 for "never post a clip of a campaign that is not accepting" (ROUND-SPEC.md, mathematical form).

Written from ROUND-SPEC.md and the public surface only, never from the implementation. The public seam is the one
documented at the top of tests/test_campaign_paused.py (autoclip.campaignstatus: constants, Reading, classify,
read_public, record, latest); read_public is the single function the tests replace.

Notation. For a campaign c and a time t, A(c, t) is the latest reading (accepting or not, with a time), age(c, t) the
age of that reading in minutes. FRESH = 60 minutes, STALE = 6 hours (360 minutes).

  PZ1 Safety        every post row of a Content Rewards campaign c made at t has A(c, t) = accepting, age <= 60.
  PZ2 Hold          A(c, t) = not  =>  no clip of c is eligible for any account at t, every such clip stays ready.
  PZ3 Liveness      A(c, t) = accepting, age <= 60  =>  the clips of c that were eligible before the rule still are.
  PZ4 Fallthrough   the top clip's campaign is not accepting and another eligible clip of an accepting campaign
                    exists  =>  the same pass posts that other clip.
  PZ5 Unreadable    page fails and last reading younger than 6 h  =>  behaves like the last reading;
                    older than (or exactly) 6 h, or no reading  =>  held.
  PZ6 Submit        a paused finding at submit  =>  exactly one expired submission row whose reason starts with
                    "campaign paused", no further attempt, no change to self-heal or failure counters.
  PZ7 Notice        over any sequence of readings the owner notices (and the warning events) equal the number of
                    transitions from accepting (or no reading) to not accepting.
  classify          proved by enumeration over a small alphabet (test_PZ_classify_exhaustive_by_enumeration).

All property tests use generated inputs with derandomize=True. Every example builds its own database in a temporary
directory, so the example counts are kept near 40. Each property also counts the situations it really exercised
(posts made, clips held) and fails when the generator never produced one, so a rule that always holds everything,
or never holds anything, cannot pass for free.

NOTE ON PZ1 AND PZ5. Read literally the two disagree: PZ5 lets a pass post on a last reading younger than 6 hours
while the page cannot be read, and PZ1 asks for an age of at most 60 minutes. PZ1 is therefore checked on every
scenario in which the page can be read; PZ5 covers the unreadable page (reported as a spec question).
"""
from __future__ import annotations

import dataclasses
import itertools
import json
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import config, db, loop
from conftest import BrowserTripwire, _PAGE, iso, make_campaign
from loopclock import FakeClock
from loopkit import _patch_everywhere
from test_campaign_paused import PostSpy, PublicPages, as_utc, cs, need, notices, warning_events, world_text

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=12)
FAR_END = iso(NOW + timedelta(days=30))
PLATFORMS = {"instagram", "youtube"}
FRESH_MIN = 60
STALE_MIN = 6 * 60
AGES = [0, 1, 30, 59, 60, 61, 90, 180, 359, 360, 361, 720]

SETTINGS = dict(max_examples=40, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much])


# ================================================================================================================
# one world per example
# ================================================================================================================
class Ctx:
    """What the shared helpers of test_campaign_paused expect of an `env`, plus the fakes of one example."""

    def __init__(self, root: Path, cfg, conn, page: PublicPages, spy: PostSpy, clock: FakeClock) -> None:
        self.root, self.cfg, self.conn, self.page, self.spy, self.clock = root, cfg, conn, page, spy, clock
        self.home = cfg.home
        self.n = 0
        self.clips: dict[str, list[str]] = {}
        self.score: dict[str, float] = {}

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(sql, params).fetchall()]

    def acct(self, account_id: str):
        return next(a for a in self.cfg.accounts if a.id == account_id)

    # -- seeding
    def campaign(self, cid: str, score: float, status: str = "joined") -> None:
        camp = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=f"Podcast Show {cid}",
                             platforms=["instagram"], cpm_by_platform={"instagram": 3.0}, ends_at=FAR_END,
                             score=float(score))
        db.save_campaign(self.conn, camp, status=status)
        self.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        self.conn.commit()
        self.clips.setdefault(cid, [])
        self.score[cid] = float(score)

    def clip(self, cid: str, score: float) -> str:
        self.n += 1
        clip_id = f"c-{self.n:03d}"
        sha = f"{self.n:064x}"
        mp4 = self.root / f"{clip_id}.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
        src = self.root / f"src-{self.n}.mp4"
        src.write_bytes(b"SOURCE")
        self.conn.execute("INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                          (sha, cid, str(src), iso(NOW - timedelta(days=10))))
        payload = {"id": clip_id, "campaign_id": cid, "source_sha256": sha, "path": str(mp4), "duration_s": 30.0,
                   "score": float(score), "best_platform": "instagram", "originality": ["storyline_edit", "context_card"],
                   "caption_preset": "bold", "card_style": "a", "phash": f"{(self.n * 0x9E3779B97F4A7C15) % (1 << 64):016x}",
                   "caption_text": "He quit a six figure job for this one idea",
                   "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"], "title": "He quit a six figure job",
                   "segments": [{"start": float(self.n * 100), "end": float(self.n * 100 + 30)}]}
        self.conn.execute("INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (clip_id, cid, sha, str(mp4), json.dumps(payload), float(score), "ready", iso(NOW - timedelta(hours=12))))
        self.conn.commit()
        self.clips[cid].append(clip_id)
        return clip_id

    def put(self, cid: str, accepting: bool, age_min: float) -> None:
        text = "Accepting submissions" if accepting else "Paused by the brand since Dec 15"
        cs.record(self.conn, cid, cs.Reading(accepting=accepting, reason=text, ts=NOW - timedelta(minutes=age_min)))

    def flag(self, cid: str) -> None:
        db.set_paused_flag(self.conn, cid, "Paused by the brand since Dec 15", NOW - timedelta(hours=1))

    # -- observation
    def eligible(self, account_id: str) -> set[str]:
        cands, _stats = loop.scan_clips(self.conn, self.acct(account_id), NOW, None, set(PLATFORMS), mark=False)
        out: set[str] = set()
        for item in cands:
            seq = item if isinstance(item, (tuple, list)) else (item,)
            rec = next(x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id"))
            out.add(str(rec.id))
        return out

    def posted(self) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self.rows(
            "SELECT p.clip_id, c.campaign_id FROM posts p JOIN clips c ON c.id = p.clip_id ORDER BY p.id")]

    def clip_status(self, clip_id: str) -> str:
        return self.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def stage(self, account: str = "ig1", now: datetime = NOW, dry: bool = False) -> dict:
        out = loop.post_stage(self.conn, self.cfg, now=now, account_id=account, dry_run=dry)
        assert out, "post_stage gave nothing"
        return out[0]


@contextmanager
def pworld():
    need()
    import autoclip.post as postmod
    import autoclip.submit as submod

    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        accounts = [{"id": a, "platform": "instagram", "niche": "podcasts", "created_at": iso(CREATED),
                     "profile_dir": f"profiles/{a}", "active_hours": [0, 23]} for a in ("ig1", "ig2")]
        (home / "accounts.yaml").write_text(json.dumps({
            "settings": {"timezone": "UTC", "data_dir": str(root / "data"), "publikclip_repo": str(root / "repo"),
                         "publikclip_home": str(root / "pkhome")},
            "accounts": accounts}), encoding="utf-8")
        cfg = config.load(home)
        conn = db.connect(cfg)
        clock = FakeClock(NOW).install(mp)
        page = PublicPages()
        _patch_everywhere(mp, cs.read_public, page)
        mp.setattr(cs, "read_public", page)
        spy = PostSpy(page)
        _patch_everywhere(mp, postmod.post, spy)
        mp.setattr("time.sleep", lambda *_a, **_k: None)
        mp.setattr(postmod, "public_check", lambda *a, **k: True, raising=False)
        mp.setattr(submod, "public_check", lambda *a, **k: True, raising=False)
        try:
            yield Ctx(root, cfg, conn, page, spy, clock)
        finally:
            conn.close()


# ================================================================================================================
# generators
# ================================================================================================================
@dataclasses.dataclass(frozen=True)
class CampSpec:
    score: float
    state: str       # none | acc | not | flag
    age: int         # minutes since the stored reading (acc, not)
    page: str        # acc | not | down
    n_clips: int


@st.composite
def camp_specs(draw, min_n: int = 1, max_n: int = 4, pages=("acc", "not")) -> list[CampSpec]:
    n = draw(st.integers(min_n, max_n))
    return [CampSpec(score=draw(st.sampled_from([10.0, 30.0, 50.0, 70.0, 90.0])),
                     state=draw(st.sampled_from(["none", "acc", "acc", "not", "not", "flag"])),
                     age=draw(st.sampled_from(AGES)), page=draw(st.sampled_from(list(pages))),
                     n_clips=draw(st.integers(1, 2))) for _ in range(n)]


def cid_of(i: int) -> str:
    return f"cr-p{i}"


def build(ctx: Ctx, specs: list[CampSpec], *, with_state: bool = True) -> None:
    for i, spec in enumerate(specs):
        cid = cid_of(i)
        ctx.campaign(cid, spec.score)
        for j in range(spec.n_clips):
            ctx.clip(cid, 60.0 + 10 * j + i)
    if with_state:
        for i, spec in enumerate(specs):
            apply_state(ctx, cid_of(i), spec)


def apply_state(ctx: Ctx, cid: str, spec: CampSpec) -> None:
    if spec.state == "acc":
        ctx.put(cid, True, spec.age)
    elif spec.state == "not":
        ctx.put(cid, False, spec.age)
    elif spec.state == "flag":
        ctx.flag(cid)


def script_pages(ctx: Ctx, specs: list[CampSpec]) -> None:
    for i, spec in enumerate(specs):
        cid = cid_of(i)
        if spec.page == "acc":
            ctx.page.accepting(cid)
        elif spec.page == "not":
            ctx.page.paused(cid)
        else:
            ctx.page.down(cid)


def held_by_state(spec: CampSpec) -> bool:
    return spec.state in ("not", "flag")


# ================================================================================================================
# PZ1 Safety
# ================================================================================================================
STATS1 = {"posts": 0, "held_present": 0}


@settings(**SETTINGS)
@given(specs=camp_specs(1, 4, pages=("acc", "not")))
def _pz1(specs) -> None:
    with pworld() as ctx:
        build(ctx, specs)
        script_pages(ctx, specs)
        ctx.stage("ig1")
        for _clip_id, cid in ctx.posted():
            reading = cs.latest(ctx.conn, cid)
            assert reading is not None, f"{cid} was posted with no reading"
            assert reading.accepting is True, f"{cid} was posted while its latest reading says not accepting"
            age = (NOW - as_utc(reading.ts)).total_seconds() / 60.0
            assert age <= FRESH_MIN, f"{cid} was posted on a reading {age} minutes old"
            STATS1["posts"] += 1
        if any(held_by_state(s) or s.page == "not" for s in specs):
            STATS1["held_present"] += 1


def test_PZ1_safety_every_post_has_a_fresh_accepting_reading():
    need()
    _pz1()
    assert STATS1["posts"] > 0, "the generator never made a post: the property was vacuous"
    assert STATS1["held_present"] > 0, "the generator never mixed in a campaign that must be held"


# ================================================================================================================
# PZ2 Hold
# ================================================================================================================
STATS2 = {"held_clips": 0}


@settings(**SETTINGS)
@given(specs=camp_specs(1, 4, pages=("acc", "not", "down")))
def _pz2(specs) -> None:
    with pworld() as ctx:
        build(ctx, specs)
        script_pages(ctx, specs)
        held = {cid_of(i): spec for i, spec in enumerate(specs) if held_by_state(spec)}
        held_clips = {c for cid in held for c in ctx.clips[cid]}
        STATS2["held_clips"] += len(held_clips)

        # the eligible set of every account, and what a dry run would post
        for account in ("ig1", "ig2"):
            assert ctx.eligible(account).isdisjoint(held_clips), f"{account} is offered a clip of a held campaign"
            planned = ctx.stage(account, dry=True)
            assert str(planned.get("clip", "")) not in held_clips, planned
        # a real pass: nothing of a held campaign is posted, every held clip stays ready, the campaigns stay joined
        ctx.stage("ig1")
        for clip_id, cid in ctx.posted():
            assert cid not in held, f"{cid} was posted"
        for cid in held:
            for clip_id in ctx.clips[cid]:
                assert ctx.clip_status(clip_id) == "ready"
            assert ctx.rows("SELECT status FROM campaigns WHERE id=?", (cid,)) == [("joined",)]


def test_PZ2_hold_a_campaign_that_is_not_accepting_offers_no_clip_and_keeps_them_ready():
    need()
    _pz2()
    assert STATS2["held_clips"] > 0, "the generator never held a clip: the property was vacuous"


# ================================================================================================================
# PZ3 Liveness
# ================================================================================================================
STATS3 = {"protected": 0}


@settings(**SETTINGS)
@given(specs=camp_specs(1, 4, pages=("acc",)))
def _pz3(specs) -> None:
    with pworld() as ctx:
        build(ctx, specs, with_state=False)
        before = {a: ctx.eligible(a) for a in ("ig1", "ig2")}       # eligible before the rule: nothing is stored
        assert before["ig1"], "setup: the clips are eligible without any reading"
        for i, spec in enumerate(specs):
            if spec.state in ("acc", "not"):
                apply_state(ctx, cid_of(i), spec)
        fresh_accepting = {c for i, s in enumerate(specs) if s.state == "acc" and s.age <= FRESH_MIN for c in ctx.clips[cid_of(i)]}
        STATS3["protected"] += len(fresh_accepting)
        for account in ("ig1", "ig2"):
            after = ctx.eligible(account)
            lost = (before[account] & fresh_accepting) - after
            assert not lost, f"{account} lost the clips {sorted(lost)} of campaigns that are accepting and fresh"


def test_PZ3_liveness_the_rule_never_removes_an_accepting_campaigns_clips():
    need()
    _pz3()
    assert STATS3["protected"] > 0, "the generator never made a fresh accepting campaign: the property was vacuous"


# ================================================================================================================
# PZ4 Fallthrough
# ================================================================================================================
STATS4 = {"passes": 0}

BAD_KINDS = ["page_not_no_reading", "page_not_stale", "stored_not", "unreadable_old"]
GOOD_KINDS = ["none", "acc_fresh", "acc_stale"]


@st.composite
def fall_specs(draw):
    bad = draw(st.lists(st.sampled_from(BAD_KINDS), min_size=1, max_size=3))
    good = draw(st.lists(st.sampled_from(GOOD_KINDS), min_size=1, max_size=2))
    ages = draw(st.lists(st.sampled_from([61, 120, 360, 720]), min_size=len(bad) + len(good), max_size=len(bad) + len(good)))
    return bad, good, ages


@settings(**SETTINGS)
@given(case=fall_specs())
def _pz4(case) -> None:
    bad, good, ages = case
    with pworld() as ctx:
        bad_ids, good_ids = [], []
        for i, kind in enumerate(bad):                      # the bad campaigns are ranked above every good one
            cid = f"cr-bad{i}"
            ctx.campaign(cid, 95.0 - i)
            ctx.clip(cid, 99.0 - i)
            bad_ids.append(cid)
            if kind == "page_not_no_reading":
                ctx.page.paused(cid)
            elif kind == "page_not_stale":
                ctx.put(cid, True, ages[i])
                ctx.page.paused(cid)
            elif kind == "stored_not":
                ctx.put(cid, False, ages[i])
                ctx.page.accepting(cid)   # held by the stored reading, the page is never asked
            else:
                ctx.put(cid, True, max(ages[i], STALE_MIN))
                ctx.page.down(cid)
        for j, kind in enumerate(good):
            cid = f"cr-good{j}"
            ctx.campaign(cid, 50.0 - j)
            ctx.clip(cid, 70.0 - j)
            good_ids.append(cid)
            ctx.page.accepting(cid)
            if kind == "acc_fresh":
                ctx.put(cid, True, 10)
            elif kind == "acc_stale":
                ctx.put(cid, True, ages[len(bad) + j])
        out = ctx.stage("ig1")
        STATS4["passes"] += 1
        assert out["action"] == "post", f"the pass posted nothing although an accepting campaign had a clip: {out}"
        posted = ctx.posted()
        assert len(posted) == 1 and posted[0][1] in good_ids, posted
        for cid in bad_ids:
            for clip_id in ctx.clips[cid]:
                assert ctx.clip_status(clip_id) == "ready"


def test_PZ4_fallthrough_the_pass_posts_the_next_clip_from_an_accepting_campaign():
    need()
    _pz4()
    assert STATS4["passes"] > 0


# ================================================================================================================
# PZ5 Unreadable page
# ================================================================================================================
STATS5 = {"posted": 0, "held": 0}


@settings(**SETTINGS)
@given(kind=st.sampled_from(["none", "acc", "not"]), age=st.sampled_from(AGES),
       exc=st.sampled_from([OSError("connection reset by peer"), TimeoutError("timed out"), RuntimeError("HTTP 503")]))
def _pz5(kind, age, exc) -> None:
    with pworld() as ctx:
        ctx.campaign("cr-u", 80.0)
        clip_id = ctx.clip("cr-u", 90.0)
        if kind == "acc":
            ctx.put("cr-u", True, age)
        elif kind == "not":
            ctx.put("cr-u", False, age)
        ctx.page.down("cr-u", exc)
        out = ctx.stage("ig1")
        # LI2: unknown intake never posts blindly regardless of prior reading age
        assert ctx.posted() == [] and out["action"] == "skip", (kind, age, out)  # LI2
        assert ctx.clip_status(clip_id) == "ready"  # LI2
        STATS5["held"] += 1
        if kind in ("none", "acc"):
            assert "status unknown" in world_text(ctx, out), "LI2: unreadable campaign says status unknown"  # LI2
            STATS5["posted"] += 1
        last = cs.latest(ctx.conn, "cr-u")
        if kind == "acc":
            # LI2: a failed read never overwrites the last campaign reading
            assert last is not None and last.accepting is True  # LI2
            assert (NOW - as_utc(last.ts)) == timedelta(minutes=age), "LI2: prior reading untouched"  # LI2


def test_PZ5_unreadable_page_behaves_like_the_last_reading_until_6_hours_then_holds():
    need()
    _pz5()
    assert STATS5["posted"] > 0 and STATS5["held"] > 0


# ================================================================================================================
# PZ6 Submit
# ================================================================================================================
STATS6 = {"cases": 0}


@contextmanager
def fake_marketplace(text: str):
    """The marketplace page of the conftest tripwire: it shows `text`, has no submit button, and time runs on a
    virtual clock (what the marketplace_page fixture does, without a pytest fixture)."""
    import time as _time

    import conftest

    offset = [0.0]
    real_monotonic, real_time = _time.monotonic, _time.time

    def _sleep(seconds=0, *_a, **_k):
        offset[0] += float(seconds or 0)

    def _tick(real):
        def clock():
            offset[0] += 0.05
            return real() + offset[0]
        return clock

    reset = dict(active=False, text="", clicked=False, typed="", button=True, pressed=False, ticked=False, accepting=False)
    try:
        with patch.object(_time, "sleep", _sleep), patch.object(_time, "monotonic", _tick(real_monotonic)), \
                patch.object(_time, "time", _tick(real_time)):
            _PAGE.update(active=True, text=text, clicked=False, typed="", pressed=False, ticked=False, accepting=False,
                         button=False)
            conftest.set_submit_button(False)
            yield
    finally:
        _PAGE.update(reset)


def failure_state(ctx: Ctx) -> dict:
    return {"kv": ctx.rows("SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' OR key LIKE 'cooldown:%' "
                           "OR key LIKE 'post_attempts:%' OR key LIKE 'fail:%' ORDER BY key"),
            "fix": ctx.rows("SELECT sig FROM fix_signatures"),
            "events": ctx.rows("SELECT account_id, kind FROM account_events ORDER BY ts, kind")}


@settings(**SETTINGS)
@given(prefix=st.sampled_from(["Paused by the brand since", "Out of budget since", "The brand requested a refund on",
                               "This campaign is paused since"]),
       day=st.integers(1, 28), extra_passes=st.integers(1, 4), step_min=st.sampled_from([1, 5, 10]))
def _pz6(prefix, day, extra_passes, step_min) -> None:
    text = f"{prefix} Dec {day}"
    with pworld() as ctx:
        db.save_campaign(ctx.conn, make_campaign(id="cr-1", ends_at=FAR_END), status="joined")
        posted_at = NOW - timedelta(minutes=3)
        ctx.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("c-sub", "cr-1", "s" * 64, str(ctx.root / "c-sub.mp4"), "{}", 80.0, "posted", iso(CREATED)))
        ctx.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, verified_public, "
            "short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("c-sub", "ig1", "instagram", "k-pz6", "published", "https://www.instagram.com/reel/PZ6/", "PZ6", 1, 1, iso(posted_at)))
        ctx.conn.commit()
        pid = ctx.rows("SELECT id FROM posts")[0][0]
        before = failure_state(ctx)
        tripwire = BrowserTripwire()
        tripwire.reset()
        from autoclip.submit import window as swin
        with fake_marketplace(text):
            ctx.clock.set(NOW)
            first = loop.submit_stage(ctx.conn, ctx.cfg, now=NOW, post_id=pid)
            rows = ctx.rows("SELECT status FROM submissions WHERE post_id=?", (pid,))
            assert rows == [], f"LI3/LI4: no final row inside 30m window: {(text, rows, first)}"  # LI3, LI4
            assert swin.intake_hold(ctx.conn, pid) is not None  # LI4
            assert f"campaign paused: {text}".casefold() in world_text(ctx, first)
            touched = len(tripwire.calls)
            assert touched > 0, "the paused finding came from reading the page"
            expiry_time = posted_at + timedelta(minutes=31)
            ctx.clock.set(expiry_time)
            loop.submit_stage(ctx.conn, ctx.cfg, now=expiry_time, post_id=pid)
            rows = ctx.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (pid,))
            assert len(rows) == 1 and str(rows[0][0]).lower() == "expired", rows  # LI5
            assert text.casefold() in str(rows[0][1]).casefold(), rows  # LI5
            after_expiry_calls = len(tripwire.calls)
            for k in range(1, extra_passes + 1):
                moment = expiry_time + timedelta(minutes=k * step_min)
                ctx.clock.set(moment)
                loop.submit_stage(ctx.conn, ctx.cfg, now=moment, post_id=pid)
            assert len(tripwire.calls) == after_expiry_calls, "LI5: no further submit attempt after expiry"  # LI5
        assert ctx.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (pid,)) == rows
        assert failure_state(ctx) == before, "LI4: self-heal, lane mutes and failure counters are untouched"  # LI4
        latest = cs.latest(ctx.conn, "cr-1")
        assert latest is not None and latest.accepting is False and len(latest.reason) <= 200
        assert len(warning_events(ctx, "cr-1")) == 1
        assert len(notices(ctx)) == 1  # LI5: 1 campaign pause notice
        from selfimprovekit import needs_you_text
        exp_notices = [ln for ln in needs_you_text(ctx.cfg).splitlines() if ln.lstrip().startswith("- ") and (f"Post {pid} " in ln or f"post {pid} " in ln.lower())]
        assert len(exp_notices) == 1, exp_notices  # LI5: 1 post-specific expiry notice
        STATS6["cases"] += 1


def test_PZ6_submit_a_paused_finding_closes_the_submission_once_without_failure_counts():
    need()
    _pz6()
    assert STATS6["cases"] > 0


# ================================================================================================================
# PZ7 Idempotent notice
# ================================================================================================================
STATS7 = {"transitions": 0, "repeats": 0}


@st.composite
def reading_sequences(draw):
    n = draw(st.integers(2, 7))
    return [(draw(st.integers(0, 1)), draw(st.sampled_from(["scout", "scout", "post"])), draw(st.booleans()))
            for _ in range(n)]


@settings(**SETTINGS)
@given(steps=reading_sequences())
def _pz7(steps) -> None:
    from autoclip import scout

    with pworld() as ctx:
        ids = ["cr-a", "cr-b"]
        for k, cid in enumerate(ids):
            ctx.campaign(cid, 80.0 - 10 * k)
            ctx.clip(cid, 90.0 - 10 * k)
            ctx.clip(cid, 85.0 - 10 * k)
        state: dict[str, bool | None] = {cid: None for cid in ids}   # what the stored latest reading said last
        transitions = 0
        for i, (which, op, accepting) in enumerate(steps):
            t = NOW + timedelta(hours=3 * i)
            ctx.page.now = t
            ctx.clock.set(t)
            cid = ids[which]
            (ctx.page.accepting if accepting else ctx.page.paused)(cid)
            if op == "scout":
                client = SimpleNamespace(request_count=0, close=lambda: None, tripped=None)
                listing = [db.get_campaign(ctx.conn, c) for c in ids]
                src = SimpleNamespace(name="contentrewards", fetch=lambda _ctx, items=listing: [dataclasses.replace(c) for c in items])
                scout.run(ctx.conn, ctx.cfg, adapters=[src], client=client, now=t)
            else:
                ctx.stage("ig1", now=t)
            for c in ids:
                reading = cs.latest(ctx.conn, c)
                seen = None if reading is None else reading.accepting
                if seen is False and state[c] is not False:
                    transitions += 1
                elif seen is False and state[c] is False:
                    STATS7["repeats"] += 1
                state[c] = seen
            assert len(notices(ctx)) == transitions, (i, steps, notices(ctx))
            assert len(warning_events(ctx)) == transitions, (i, steps)
        STATS7["transitions"] += transitions


def test_PZ7_notice_one_per_transition_into_not_accepting_over_any_sequence():
    need()
    _pz7()
    assert STATS7["transitions"] > 0, "no reading was ever stored as not accepting by the scout or the post stage"
    assert STATS7["repeats"] > 0, "the generator never repeated a not accepting reading"


# ================================================================================================================
# classify: a proof by enumeration (no sampling)
# ================================================================================================================
def test_PZ_classify_exhaustive_by_enumeration():
    """classify(d, s) is accepting iff d == "active" and strip(s) starts with "accepting" ignoring case.

    This is a proof by enumeration: every pair of the two alphabets below is checked (data statuses by status lines,
    including None, the empty line, whitespace only, other prefixes and lines longer than 200 characters).
    The alphabets contain every shape the rule distinguishes: missing, empty, matching prefix in each case and with
    padding, prefixes that only look alike, and a long line that must be cut."""
    need()
    data_alphabet = [None, "", "active", "paused", "completed", "closed", "draft", "pending", "inactive"]
    lines = [None, "", " ", "\t\n", "Accepting", "accepting", "ACCEPTING", "AcCePtInG submissions", "  Accepting submissions  ",
             "\tAccepting until Dec 30\n", "Accepting " + "x" * 400, "Not accepting submissions", "not accepting",
             "Currently accepting", "Re-accepting", "Unaccepting", "Paused by the brand since Dec 15", "Out of budget",
             "Refunded", "Closed", "Completed", "Pending review", "Accept", "Not " + "accepting " * 60]
    accepted = 0
    for data_status, line in itertools.product(data_alphabet, lines):
        expected = data_status == "active" and line is not None and line.strip().lower().startswith("accepting")
        got, reason = cs.classify(data_status, line)
        assert got is expected, (data_status, line)
        assert isinstance(reason, str) and len(reason) <= 200, (data_status, line, len(reason))
        if not expected:
            assert reason.strip(), (data_status, line)
        accepted += expected
    assert accepted == 7, "the enumeration contains exactly the 7 accepting lines under data status active"
