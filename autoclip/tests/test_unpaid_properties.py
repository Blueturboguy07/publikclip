"""One generated-input test per rule UC1 to UC9 (docs/INVARIANTS.md, last section).

Every example builds its own home and database and runs the real stages against the fake sites of unpaidkit. Examples
are derandomized, so the inputs are the same on every run.
"""
from __future__ import annotations

import hashlib
import itertools
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from unpaidkit import (CARD, HIDDEN_CARD, HOOK_LAYER, LICENCE, STORY, World, account, distinct_line, flip,
                       hashtags_that_go_out, phash_of, posted_as_stored)

SETTINGS = dict(deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow,
                                       HealthCheck.data_too_large, HealthCheck.filter_too_much])
_SEQ = itertools.count()
ACCTS = ("ig1", "ig2", "yt1")
PLATFORM = {"ig1": "instagram", "ig2": "instagram", "yt1": "youtube"}


@pytest.fixture
def new_world(make_env, monkeypatch):
    """A fresh world per generated example. Each one gets its own folder, removed at the end of the test."""
    root = tempfile.TemporaryDirectory(prefix="unpaid-")
    opened: list[World] = []

    def make(accounts=None) -> World:
        for old in opened:
            old.conn.close()
        opened.clear()
        n = next(_SEQ)
        d = Path(root.name) / str(n)
        d.mkdir()
        w = World(make_env, monkeypatch, d, accounts, name=f"h{n}")
        opened.append(w)
        return w

    yield make
    for old in opened:
        old.conn.close()
    root.cleanup()


OUTCOMES = st.lists(st.sampled_from(["ok", "ok", "fail", "unknown_live", "unknown_dead", "crash_before", "crash_after"]),
                    max_size=5)
SCRIPTS = st.fixed_dictionaries({a: OUTCOMES for a in ACCTS})
PLANS = st.lists(st.tuples(st.sampled_from(ACCTS), st.booleans(), st.integers(0, 60)), min_size=1, max_size=6)
PAID = st.lists(st.tuples(st.sampled_from(["instagram", "youtube"]), st.integers(1, 99), st.integers(0, 60)), max_size=4)


def days_of_posting(w: World, plan, paid, script, *, hours=96, restarts=(), step=40):
    """Clips arrive at their hour, uploads end as scripted, the bot is restarted at the given hours."""
    w.site.script = {a: list(v) for a, v in script.items()}
    start = w.now
    todo = sorted([(h, 0, f"u{i}", acct, first) for i, (acct, first, h) in enumerate(plan)]
                  + [(h, 1, f"p{i}", plat, score) for i, (plat, score, h) in enumerate(paid)])
    pending_restarts = sorted(restarts)
    paid_ids = []

    def each():
        gone = (w.now - start).total_seconds() / 3600
        while todo and todo[0][0] <= gone:
            _h, kind, name, where, extra = todo.pop(0)
            if kind == 0:
                w.add_unpaid(name, where, before_paid=extra)
            else:
                paid_ids.append(w.add_paid(name, where, score=extra))
        while pending_restarts and pending_restarts[0] <= gone:
            pending_restarts.pop(0)
            w.restart()
        w.recover()

    each()
    w.run(hours, step, each=each)
    return paid_ids


# ---------------------------------------------------------------------------------------------------------------- UC1
WORD = st.sampled_from("He She They Nobody the a cuts salts waits and because regrets says explains that host man guest "
                       "thirty years, dinner knife. slow... Really? NBA it's (again) 50% of crème 🔪 & or to is".split())
LINE = st.lists(WORD, min_size=2, max_size=14).map(" ".join)
TAG = st.from_regex(r"#[a-zA-Z][a-zA-Z0-9]{2,11}", fullmatch=True)


@settings(max_examples=80, **SETTINGS)
@given(lines=st.lists(LINE, min_size=1, max_size=4), blank=st.booleans(), where=st.integers(0, 4),
       tags=st.lists(st.one_of(TAG, TAG, st.sampled_from(["#fyp", "#Reels", "#VIRAL", "#knife", "#Knife"])), max_size=7), acct=st.sampled_from(["ig1", "yt1"]),
       outcome=st.sampled_from(["ok", "unknown_live"]))
def test_uc1_property_word_for_word(new_world, lines, blank, where, tags, acct, outcome):
    lines = [*lines[:max(1, where)], LICENCE, *lines[max(1, where):]]
    w = new_world()
    made = w.add_unpaid("u", acct, caption=("\n\n" if blank else "\n").join(lines), tags=tags)
    w.site.script[acct] = [outcome]
    w.run(30, 60)
    live = w.live("u")
    # Not posted exactly when the poster's clean-up would change the text.
    from autoclip.post.captions import build_caption

    out = hashtags_that_go_out(made.tags)
    typed = made.caption + ("\n\n" + " ".join(out) if out else "")
    assert len(live) == int(build_caption(typed, out) == typed)
    for rec in live:
        assert posted_as_stored(made, rec) is None
    if live and outcome == "unknown_live":
        assert w.rows("SELECT status FROM posts WHERE clip_id='u'") == [("published",)], "the check did not recognise it"


# ---------------------------------------------------------------------------------------------------------------- UC2
@settings(max_examples=40, **SETTINGS)
@given(plan=PLANS, paid=PAID, script=SCRIPTS, niches=st.lists(st.sampled_from(["podcasts", "gaming", "music", ""]),
                                                              min_size=3, max_size=3))
def test_uc2_property_only_its_own_account(new_world, plan, paid, script, niches):
    w = new_world([account(a, PLATFORM[a], niche=n) for a, n in zip(ACCTS, niches)])
    days_of_posting(w, plan, paid, script)
    for name, made in w.unpaid.items():
        assert {t["account"] for t in w.tries(name)} <= {made.account}
        assert {r[0] for r in w.rows("SELECT account_id FROM posts WHERE clip_id=?", (name,))} <= {made.account}


# ---------------------------------------------------------------------------------------------------------------- UC3
@settings(max_examples=40, **SETTINGS)
@given(plan=PLANS, paid=PAID, script=SCRIPTS)
def test_uc3_property_no_submission_no_earnings(new_world, plan, paid, script):
    w = new_world()
    paid_ids = days_of_posting(w, plan, paid, script, hours=60, step=10)
    unpaid_posts = {p for name in w.unpaid for p in w.post_ids(name)}
    assert not unpaid_posts & {c["post_id"] for c in w.desk.calls}
    for pid in unpaid_posts:
        for status, *money in w.rows("SELECT status, paid_usd, accrued_gross_usd, accrued_net_usd FROM submissions "
                                     "WHERE post_id=?", (pid,)):
            assert status == "expired" and not any(money)
    # and the paid ones beside them are handed in: every paid clip whose upload was seen to work
    handed = {c["post_id"] for c in w.desk.calls}
    for cid in paid_ids:
        if any(t["outcome"] == "ok" for t in w.tries(cid)):
            assert set(w.post_ids(cid)) & handed, f"paid clip {cid} went live and was never handed in"


# ---------------------------------------------------------------------------------------------------------------- UC4
@settings(max_examples=60, **SETTINGS)
@given(plan=PLANS, paid=PAID, script=SCRIPTS, restarts=st.lists(st.integers(1, 90), max_size=4),
       readable=st.booleans())
def test_uc4_property_live_at_most_once(new_world, plan, paid, script, restarts, readable):
    """Over failures, lost outcomes, power cuts and restarts. After a share click nothing is uploaded again."""
    w = new_world()
    w.site.readable = readable
    days_of_posting(w, plan, paid, script, restarts=restarts)
    for name in w.unpaid:
        outcomes = [t["outcome"] for t in w.tries(name)]
        assert len(w.live(name)) <= 1
        clicked = [i for i, o in enumerate(outcomes) if o not in ("fail", "crash_before", "challenge")]
        assert clicked in ([], [len(outcomes) - 1]), f"{name} was uploaded again after a share click: {outcomes}"


# ---------------------------------------------------------------------------------------------------------------- UC5
@settings(max_examples=40, **SETTINGS)
@given(first=st.lists(st.booleans(), min_size=6, max_size=6), ages=st.lists(st.integers(0, 14), min_size=3, max_size=3),
       hours=st.lists(st.tuples(st.integers(0, 14), st.integers(4, 9)), min_size=3, max_size=3),
       caps=st.lists(st.sampled_from([None, 1]), min_size=3, max_size=3), script=SCRIPTS,
       block=st.one_of(st.none(), st.tuples(st.sampled_from(ACCTS), st.integers(0, 40))),
       pause=st.one_of(st.none(), st.tuples(st.integers(0, 40), st.integers(3, 30))))
def test_uc5_property_the_slots_of_a_paid_clip_and_no_others(new_world, first, ages, hours, caps, script, block, pause):
    """The same days twice: once every waiting clip is paid, once every one is unpaid. The uploads must happen at the
    same minutes on the same accounts, whatever the account's age, window, cap, stop, or a PAUSE in between."""
    runs = []
    for kind in ("paid", "unpaid"):
        accts = [account(a, PLATFORM[a], days_old=n, active_hours=[lo, lo + span], **({"caps": {"daily_cap": c}} if c else {}))
                 for a, n, (lo, span), c in zip(ACCTS, ages, hours, caps)]
        w = new_world(accts)
        w.site.script = {a: [o for o in v if not o.startswith("crash")] for a, v in script.items()}
        # One platform's paid clips serve both of its accounts, so only one Instagram account takes part per run.
        for i, f in enumerate(first):
            for a in ("ig1", "yt1"):
                if kind == "paid":
                    w.add_paid(f"{a}{i}", PLATFORM[a])
                else:
                    w.add_unpaid(f"{a}-{i}", a, before_paid=f)
        w.conn.execute("SELECT 1")
        w.block_account("ig2")
        w.block_account("ig2", w.now + timedelta(days=1.9))
        if block and block[0] != "ig2":
            w.block_account(block[0], w.now + timedelta(hours=block[1]) - timedelta(hours=47))
        start = w.now

        def each():
            gone = (w.now - start).total_seconds() / 3600
            if pause:
                p = w.env.home / "PAUSE"
                if pause[0] <= gone < sum(pause):
                    p.write_text("x")
                elif p.exists():
                    p.unlink()

        w.run(72, 30, each=each)
        runs.append([(r["at"], r["account"], r["outcome"]) for r in w.site.attempts])
        for r in w.site.attempts:
            lo, span = dict(zip(ACCTS, hours))[r["account"]]
            assert lo <= r["at"].hour + r["at"].minute / 60 <= lo + span
        for a, b in zip(w.site.live, w.site.live[1:]):
            assert b["at"] - a["at"] >= timedelta(minutes=15 if a["account"] != b["account"] else 180)
    assert runs[1] == runs[0]


# ---------------------------------------------------------------------------------------------------------------- UC6
@settings(max_examples=50, **SETTINGS)
@given(plan=st.lists(st.tuples(st.sampled_from(["ig1", "yt1"]), st.booleans(), st.integers(0, 50)), min_size=1, max_size=6),
       paid=PAID)
def test_uc6_property_marked_before_paid_before_unmarked(new_world, plan, paid):
    """At every upload: a paid clip never goes while a marked clip of that account waits, an unmarked clip never goes
    while a paid clip of that platform waits. (One account per platform, every clip is fine to post.)"""
    w = new_world([account("ig1", "instagram"), account("yt1", "youtube")])
    waiting: dict[str, tuple] = {}
    seen = []

    def on_upload(rec):
        seen.append((w.names[rec["sha"]], rec["account"], dict(waiting)))
        waiting.pop(w.names[rec["sha"]], None)

    w.site.on_upload = on_upload
    real_unpaid, real_paid = w.add_unpaid, w.add_paid

    def add_unpaid(name, acct, before_paid):
        real_unpaid(name, acct, before_paid=before_paid)
        waiting[name] = (acct, 0 if before_paid else 2)

    def add_paid(name, platform, score):
        cid = real_paid(name, platform, score=score)
        waiting[cid] = ({"instagram": "ig1", "youtube": "yt1"}[platform], 1)
        return cid

    w.add_unpaid, w.add_paid = add_unpaid, add_paid
    days_of_posting(w, plan, paid, {}, hours=24 * 6)
    assert seen
    for cid, acct, queue in seen:
        best = min(rank for a, rank in queue.values() if a == acct)
        assert queue[cid][1] == best, f"{cid} went out while a better one waited: {queue}"


# ---------------------------------------------------------------------------------------------------------------- UC7
@settings(max_examples=60, **SETTINGS)
@given(acct=st.sampled_from([*ACCTS, "ig9", "IG1", "", "ig1 "]), content=st.binary(min_size=1, max_size=64),
       told=st.one_of(st.none(), st.binary(min_size=0, max_size=64)),
       caption=st.sampled_from(["with", "cut", "without", "other case"]), taken=st.booleans(), data=st.data())
def test_uc7_property_add_takes_exactly_the_right_input(new_world, acct, content, told, caption, taken, data):
    w = new_world()
    if taken:
        w.add_unpaid("u", "ig1")
    before = w.rows("SELECT * FROM clips")
    text = {"with": w.caption(), "without": "A line of text\n\nand more", "other case": w.caption(licence=LICENCE.upper()),
            "cut": w.caption(licence=LICENCE[:data.draw(st.integers(0, len(LICENCE) - 1))])}[caption]
    body = b"\x00\x00\x00\x18ftypmp42"
    sha = hashlib.sha256(body + (content if told is None else told)).hexdigest()
    ok = acct in ACCTS and caption == "with" and (told is None or told == content) and not taken
    try:
        w.add_unpaid("u", acct, content=content, caption=text, sha=sha)
        stored = True
    except Exception:
        stored = False
    assert stored is ok
    if not stored:
        assert w.rows("SELECT * FROM clips") == before
        return
    # the stored file changes by one byte somewhere: never posted
    p = Path(w.unpaid["u"].path)
    if data.draw(st.booleans(), label="damage"):
        raw = bytearray(p.read_bytes())
        raw[data.draw(st.integers(0, len(raw) - 1))] ^= data.draw(st.integers(1, 255))
        p.write_bytes(bytes(raw))
        w.run(30, 60)
        assert w.site.attempts == []
    else:
        w.run(30, 60)
        assert len(w.live("u")) == 1


# ---------------------------------------------------------------------------------------------------------------- UC8
LINE_OLD = "He salted the board before the meat touched it"


@settings(max_examples=60, **SETTINGS)
@given(layers=st.lists(st.sampled_from([HIDDEN_CARD, CARD, STORY, {**CARD, "adds_info": False}]), max_size=3),
       bits=st.integers(0, 16), look_acct=st.sampled_from(ACCTS), hook_same=st.booleans(), hook_acct=st.sampled_from(ACCTS),
       acct=st.sampled_from(["ig1", "yt1"]), before_paid=st.booleans())
def test_uc8_property_layer_look_and_hook(new_world, layers, bits, look_acct, hook_same, hook_acct, acct, before_paid):
    w = new_world()
    ph = phash_of("old picture")
    w.already_posted(look_acct, phash=ph, days_ago=5)
    w.already_posted(hook_acct, hook=LINE_OLD, days_ago=4)
    line = LINE_OLD if hook_same else distinct_line(77)
    w.add_unpaid("u", acct, caption=w.caption(line), layers=[{**HOOK_LAYER, "text": line}, *layers], phash=flip(ph, bits),
                 before_paid=before_paid)
    w.run(30, 60)
    visible = CARD in layers or STORY in layers
    look_alike = PLATFORM[look_acct] == PLATFORM[acct] and bits <= 6
    repeated = hook_same and hook_acct == acct
    assert len(w.live("u")) == int(visible and not look_alike and not repeated)


# ---------------------------------------------------------------------------------------------------------------- UC9
REASONS = ("changed", "gone", "no_layer", "hidden_only", "look_alike", "hook", "posted", "lost", "stopped account")
UNPOSTABLE = st.lists(st.tuples(st.sampled_from(REASONS), st.sampled_from(ACCTS), st.booleans()), min_size=1, max_size=5)
WAITING_PAID = st.lists(st.tuples(st.sampled_from(["instagram", "instagram", "youtube"]), st.integers(1, 99), st.integers(0, 3)),
                        min_size=2, max_size=6)
OLD = st.lists(st.tuples(st.sampled_from(ACCTS), st.integers(1, 9)), max_size=5)
AGES = st.lists(st.sampled_from([4, 30, 30, 30]), min_size=3, max_size=3)


def _two_bots(new_world, reasons, paid, old, stopped, ages) -> list[tuple]:
    """Two bots with the same accounts, posts and paid clips; the second one also holds the unpaid clips. For each: the
    uploads of two days (minute, account, which paid clip) and the plan shown to the owner before them."""
    from autoclip import loop

    results = []
    for with_unpaid in (False, True):
        w = new_world([account(a, PLATFORM[a], days_old=n) for a, n in zip(ACCTS, ages)])
        for i, (a, d) in enumerate(old):
            w.already_posted(a, days_ago=d + i / 24)
        w.already_posted("ig1", days_ago=11, hook=LINE_OLD, phash=phash_of("seen"))
        w.already_posted("ig2", days_ago=11, hook=LINE_OLD, phash=phash_of("seen2"))
        w.already_posted("yt1", days_ago=11, hook=LINE_OLD, phash=phash_of("seen"))
        # A post that an unpaid clip made in the past counts for pacing in both bots, so both have it.
        for i, (k, a, _first) in enumerate(reasons):
            if k in ("posted", "lost") and not with_unpaid:
                w.already_posted(a, days_ago=6 + i, phash=phash_of(f"u{i}"), hook=distinct_line(500 + i),
                                 status="published" if k == "posted" else "lost")
        for name in stopped:
            w.block_account(name)
        ids = [w.add_paid(f"p{i}", plat, score=score, campaign=f"cr-{plat}-{camp}", title=f"Podcast {camp}",
                          hook=distinct_line(800 + i)) for i, (plat, score, camp) in enumerate(paid)]
        if with_unpaid:
            for i, (k, a, before) in enumerate(reasons):
                _unpostable(w, f"u{i}", k, a, before, i, stopped)
        rank = {cid: n for n, cid in enumerate(ids)}
        shown = {r["account"]: rank.get(str(r["clip"]), r["clip"]) for r in loop.plan_posts(w.conn, w.cfg, w.now)}
        w.run(48, 30)
        results.append(([(r["at"], r["account"], rank.get(w.names[r["sha"]], w.names[r["sha"]])) for r in w.site.attempts],
                        shown))
    return results


@settings(max_examples=70, **SETTINGS)
@given(reasons=UNPOSTABLE, paid=WAITING_PAID, old=OLD, stopped=st.sets(st.sampled_from(ACCTS), max_size=1), ages=AGES)
def test_uc9_property_without_a_postable_unpaid_clip_nothing_changes(new_world, reasons, paid, old, stopped, ages):
    """Unpaid clips that are unpostable for any reason: both bots choose the same paid clip for the same account at the
    same minute."""
    bare, holding = _two_bots(new_world, reasons, paid, old, stopped, ages)
    assert bare[0], "control: something must be posted"
    assert holding[0] == bare[0]
    assert holding[1] == bare[1], "the plan shown to the owner differs"


@settings(max_examples=15, **SETTINGS)
@given(acct=st.sampled_from(ACCTS), before=st.booleans(), paid=WAITING_PAID, ages=AGES)
def test_uc9_property_a_clip_refused_by_the_last_check_changes_nothing(new_world, acct, before, paid, ages):
    """The same, for a clip that the check right before posting refuses (a voice code on its card, SC1)."""
    bare, holding = _two_bots(new_world, [("voice", acct, before)], paid, [], set(), ages)
    assert holding[0] == bare[0]


def _unpostable(w: World, name: str, why: str, acct: str, before: bool, i: int, stopped) -> None:
    if why == "stopped account" and acct not in stopped:
        why = "changed"
    line = distinct_line(500 + i)
    kw: dict = dict(before_paid=before, phash=phash_of(name), caption=w.caption(line))
    if why == "no_layer":
        kw["layers"] = [HOOK_LAYER]
    elif why == "hidden_only":
        kw["layers"] = [HOOK_LAYER, HIDDEN_CARD]
    elif why == "look_alike":
        kw["phash"] = flip(phash_of("seen2" if acct == "ig2" else "seen"), 3)
    elif why == "hook":
        kw.update(caption=w.caption(LINE_OLD), layers=[{**HOOK_LAYER, "text": LINE_OLD}, CARD])
    elif why == "voice":
        kw["layers"] = [HOOK_LAYER, {**CARD, "text": "SPEAKER_1 owns the restaurant."}]
    try:
        made = w.add_unpaid(name, acct, **kw)
    except Exception:
        assert why in ("no_layer", "hidden_only", "voice"), f"add refused a clip that is fine to store ({why})"
        return
    if why == "changed":
        Path(made.path).write_bytes(b"something else")
    elif why == "gone":
        Path(made.path).unlink()
    elif why in ("posted", "lost"):
        w.env.seed.clip_ids[str(made.path)] = name
        w.env.seed.post(acct, w.now - timedelta(days=6 + i), platform=PLATFORM[acct], key=f"k-{name}",
                        video_path=str(made.path), status="published" if why == "posted" else "lost")
        w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (name,))
        w.conn.commit()
