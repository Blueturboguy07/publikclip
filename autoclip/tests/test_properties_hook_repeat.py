"""Property tests for the hook repeat rule (ROUND-SPEC.md, mathematical form): HK1, HK-S, HK-N, HK3, HK-I, HK7.

Written against ROUND-SPEC.md only, without reading autoclip/src. Every property is derandomized and carries a
situation guard: the property test fails when its generator never produced the situation the property guards
(a generator that only made harmless inputs would pass for the wrong reason).

The expectations are decided by an independent reference model written from the spec definitions
(ref_words, ref_same_hook), never by the code under test.
"""
from __future__ import annotations

import json
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from autoclip import config, db, loop
from conftest import iso, make_campaign
from test_hook_repeat import hadamard_hash

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
FAR_END = iso(NOW + timedelta(days=25))
ACTIVE = {"instagram", "youtube"}
POD_TITLE = "Clip the Daily Podcast"
MODE_ONLY_EVIDENCE = {"track_label": "", "hook_overlay_text": "", "mode": "music"}
WINDOW = 5

STOP = ["a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "is", "it", "this", "that"]
POOL_A = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo",
          "lima", "2m", "don't", "trade", "lost"]
POOL_B = ["quartz", "walnut", "harbor", "violet", "meadow", "copper", "ember", "glacier", "saffron", "tundra",
          "orchid", "pebble"]
SEPARATORS = [" ", "  ", "\t", " , ", " ... ", " - ", " ! "]  # no newline: the hook is the FIRST caption line
EDGES = ["", "", "", "!", "?", ".", ",", "$", "(", ")", "\"", "!!"]  # no "#": a stored line starting a word with # reads as a hashtag to the caption builder
LINES = [["alpha", "bravo", "charlie", "delta"], ["echo", "foxtrot", "golf", "hotel"], ["india", "juliet", "kilo", "lima"]]


# ----------------------------------------------------------------------------------------------------------
# Reference model (the spec definitions)
# ----------------------------------------------------------------------------------------------------------
def ref_words(s: str) -> frozenset[str]:
    out = []
    for ch in s.lower():
        out.append(ch if (ch.isalpha() or ch.isdigit() or ch == "'") else " ")
    toks = "".join(out).split()
    return frozenset(t for t in toks if len(t) > 1 and t not in set(STOP))


def ref_sim(s: str, t: str) -> Fraction:
    a, b = ref_words(s), ref_words(t)
    u = a | b
    return Fraction(len(a & b), len(u)) if u else Fraction(0)


def ref_same_hook(s: str, t: str) -> bool:
    a, b = ref_words(s), ref_words(t)
    if not a:
        return False
    if a == b:
        return True
    return len(a | b) >= 4 and ref_sim(s, t) >= Fraction(4, 5)


# ----------------------------------------------------------------------------------------------------------
# Strategies
# ----------------------------------------------------------------------------------------------------------
@st.composite
def render(draw, words: list[str], with_noise: bool = True) -> str:
    """Render words as a hook text: random case, edge punctuation, separators, extra stop words and single chars.

    Edge punctuation never sits inside a token, so the set of words(.) of the result is exactly `words`
    (plus nothing: stop words and single characters are dropped by the definition)."""
    parts: list[str] = []
    order = draw(st.permutations(words)) if words else []
    for w in order:
        if with_noise:
            case = draw(st.sampled_from(["lower", "upper", "title", "keep"]))
            tok = {"lower": w.lower(), "upper": w.upper(), "title": w.title(), "keep": w}[case]
            tok = draw(st.sampled_from(EDGES)) + tok + draw(st.sampled_from(EDGES))
        else:
            tok = w
        parts.append(tok)
        if with_noise and draw(st.booleans()):
            parts.append(draw(st.sampled_from(STOP + ["x", "7", "I"])))
    sep = draw(st.sampled_from(SEPARATORS)) if with_noise else " "
    text = sep.join(parts)
    if with_noise:
        text = draw(st.sampled_from(["", " ", "  "])) + text + draw(st.sampled_from(["", " ", "\n"]))
    return text


@st.composite
def word_sets(draw, pool=POOL_A, lo=0, hi=8) -> list[str]:
    n = draw(st.integers(min_value=lo, max_value=min(hi, len(pool))))
    return draw(st.lists(st.sampled_from(pool), min_size=n, max_size=n, unique=True))


@st.composite
def variant_of(draw, base: list[str]) -> list[str]:
    """base with some words dropped and some pool words added (similarity runs from 1 down to near 0)."""
    kept = [w for w in base if draw(st.integers(0, 9)) > 1]
    extra = draw(st.lists(st.sampled_from(POOL_A), max_size=3, unique=True))
    return list(dict.fromkeys(kept + extra))


@st.composite
def hook_pairs(draw):
    base = draw(word_sets(lo=0, hi=9))
    other = draw(st.one_of(variant_of(base), word_sets(lo=0, hi=9)))
    return draw(render(base)), draw(render(other))


def _run(seen: Counter, inner, **expect_positive):
    inner()
    for key, label in expect_positive.items():
        assert seen[key] > 0, f"the generator never produced the situation: {label} (seen {dict(seen)})"


# ----------------------------------------------------------------------------------------------------------
# HK-S: symmetry, reflexivity, bounds, agreement with the definition
# ----------------------------------------------------------------------------------------------------------
def test_HK_S_symmetry_reflexivity_and_definition():
    seen: Counter = Counter()

    @settings(max_examples=400, deadline=None, derandomize=True)
    @given(pair=hook_pairs())
    def inner(pair):
        s, t = pair
        ws = loop.hook_words(s)
        assert isinstance(ws, frozenset) and ws == ref_words(s)
        assert loop.hook_words(t) == ref_words(t)
        got = loop.same_hook(s, t)
        assert got is loop.same_hook(t, s), "symmetric"
        assert got is ref_same_hook(s, t), (s, t, sorted(ref_words(s)), sorted(ref_words(t)))
        assert 0 <= ref_sim(s, t) <= 1
        if ref_words(s):
            assert loop.same_hook(s, s) is True, "reflexive when words(s) is not empty"
            seen["reflexive"] += 1
        else:
            assert got is False and loop.same_hook(s, s) is False
            seen["empty"] += 1
        u = ref_words(s) | ref_words(t)
        if got:
            seen["true"] += 1
            if ref_words(s) != ref_words(t):
                seen["true_by_threshold"] += 1
            if ref_sim(s, t) == Fraction(4, 5):
                seen["exactly_point_eight"] += 1
        elif ref_words(s) and ref_words(t):
            seen["false_nonempty"] += 1
            if len(u) >= 4 and Fraction(7, 10) <= ref_sim(s, t) < Fraction(4, 5):
                seen["just_below"] += 1
            if len(u) < 4 and ref_words(s) != ref_words(t):
                seen["small_union_differs"] += 1

    _run(seen, inner, reflexive="reflexive non-empty", empty="empty word sets", true="same_hook true",
         true_by_threshold="true with unequal sets", exactly_point_eight="similarity exactly 0.8",
         false_nonempty="false with two non-empty sets", just_below="similarity in [0.7, 0.8)",
         small_union_differs="union under 4 with different sets")


# ----------------------------------------------------------------------------------------------------------
# HK-N: normalisation invariance
# ----------------------------------------------------------------------------------------------------------
@st.composite
def normalisation_cases(draw):
    base = draw(word_sets(lo=1, hi=9))
    t_words = draw(st.one_of(st.just(base), variant_of(base), word_sets(lo=0, hi=9)))
    plain = draw(render(base, with_noise=False))
    noisy = draw(render(base))
    other_noisy = draw(render(base))
    t_plain = draw(render(t_words, with_noise=False))
    t_noisy = draw(render(t_words))
    return plain, noisy, other_noisy, t_plain, t_noisy


def test_HK_N_normalisation_invariance():
    seen: Counter = Counter()

    @settings(max_examples=300, deadline=None, derandomize=True)
    @given(case=normalisation_cases())
    def inner(case):
        plain, noisy, other_noisy, t_plain, t_noisy = case
        assert loop.hook_words(plain) == loop.hook_words(noisy) == loop.hook_words(other_noisy)
        if loop.hook_words(plain):
            assert loop.same_hook(plain, noisy) is True
            assert loop.same_hook(noisy, other_noisy) is True
        assert loop.same_hook(plain, t_plain) is loop.same_hook(noisy, t_noisy)
        assert loop.same_hook(plain, t_plain) is loop.same_hook(other_noisy, t_plain)
        assert loop.same_hook(t_plain, plain) is loop.same_hook(t_noisy, noisy)
        if noisy != plain:
            seen["text_differs"] += 1
        if loop.same_hook(plain, t_plain):
            seen["match"] += 1
        else:
            seen["non_match"] += 1
        if any(w in STOP for w in noisy.lower().replace(",", " ").split()):
            seen["stop_words_added"] += 1
        if noisy != noisy.lower() and noisy != noisy.upper():
            seen["mixed_case"] += 1
        if any(ch in noisy for ch in "!?$"):
            seen["punctuation"] += 1

    _run(seen, inner, text_differs="a noisy text different from the plain one", match="pairs that match",
         non_match="pairs that do not match", stop_words_added="stop words added", mixed_case="case changes",
         punctuation="punctuation added")


# ----------------------------------------------------------------------------------------------------------
# World for the loop level properties
# ----------------------------------------------------------------------------------------------------------
class World:
    def __init__(self, root: Path, cfg, conn) -> None:
        self.root, self.cfg, self.conn = root, cfg, conn
        self.n = 0

    def acct(self, account_id: str):
        return next(a for a in self.cfg.accounts if a.id == account_id)

    def add_clip(self, hook: str, *, score: float = 80.0, status: str = "ready", title: str = "x title",
                 stored_text: str | None = None, evidence: dict | None = None) -> str:
        self.n += 1
        n = self.n
        sha = f"{n:064x}"
        clip_id = f"c-{n:03d}"
        src = self.root / f"src-{sha[:12]}.mp4"
        src.write_bytes(b"SOURCE")
        self.conn.execute("INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                          (sha, "cr-pod", str(src), iso(NOW - timedelta(days=5))))
        mp4 = self.root / f"{clip_id}.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
        if evidence is not None:
            mp4.with_suffix(".evidence.json").write_text(json.dumps(evidence))
        payload = {
            "id": clip_id, "campaign_id": "cr-pod", "source_sha256": sha, "path": str(mp4), "duration_s": 30.0,
            "score": float(score), "best_platform": "instagram", "originality": ["context_card"],
            "caption_preset": "bold", "card_style": "a", "phash": hadamard_hash(n % 63 + 1),
            "caption_text": hook if stored_text is None else stored_text,
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"], "title": title,
            "segments": [{"start": 100.0, "end": 140.0}],
        }
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, "cr-pod", sha, str(mp4), json.dumps(payload), float(score), status,
             iso(NOW - timedelta(hours=12))))
        self.conn.commit()
        return clip_id

    def post(self, hook: str, account_id: str, hours_ago: float, status: str = "published", **kw) -> str:
        cid = self.add_clip(hook, status="posted", **kw)
        self.n += 1
        self.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, account_id, "instagram", f"k-{cid}-{self.n}", status,
             f"https://www.instagram.com/reel/P{self.n}/" if status == "published" else None,
             f"P{self.n}" if status == "published" else None,
             1 if status == "published" else 0, 1 if status == "published" else 0,
             iso(NOW - timedelta(hours=hours_ago))))
        self.conn.commit()
        return cid

    def elig(self, account_id: str) -> set[str]:
        cands, _stats = loop.scan_clips(self.conn, self.acct(account_id), NOW, None, set(ACTIVE), mark=False)
        out = set()
        for c in cands:
            rec = next(x for x in (c if isinstance(c, (tuple, list)) else (c,)) if hasattr(x, "campaign_id"))
            out.add(str(rec.id))
        return out

    def pick(self, account_id: str) -> str | None:
        got = loop.pick_clip(self.conn, self.acct(account_id), NOW, None, set(ACTIVE))
        if got is None:
            return None
        for x in got if isinstance(got, (tuple, list)) else (got,):
            if x is not None and hasattr(x, "campaign_id") and hasattr(x, "id"):
                return str(x.id)
        return None

    def dry(self, account_id: str) -> dict:
        out = loop.post_stage(self.conn, self.cfg, now=NOW, account_id=account_id, dry_run=True)
        assert out
        return out[0]

    def status(self, clip_id: str) -> str:
        return self.conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()[0]


@contextmanager
def make_world(*, kind: str = 'clipping'):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        accounts = [
            {"id": aid, "platform": "instagram", "niche": "podcasts", "created_at": iso(CREATED),
             "profile_dir": f"profiles/{aid}", "active_hours": [0, 23]}
            for aid in ("ig1", "ig2", "ig3")
        ]
        (home / "accounts.yaml").write_text(json.dumps({
            "settings": {"timezone": "UTC", "data_dir": str(root / "data"), "publikclip_repo": str(root / "repo"),
                         "publikclip_home": str(root / "pkhome")},
            "accounts": accounts}), encoding="utf-8")
        cfg = config.load(home)
        conn = db.connect(cfg)
        try:
            camp = make_campaign(id="cr-pod", url="https://www.contentrewards.example/c/cr-pod", title=POD_TITLE, kind=kind,
                                 platforms=["instagram"], cpm_by_platform={"instagram": 3.0}, ends_at=FAR_END)
            db.save_campaign(conn, camp, status="joined")
            yield World(root, cfg, conn)
        finally:
            conn.close()


PAST_STATUSES = ["published", "unknown", "pending", "lost", "failed", "failed_safe"]
BLOCKING = {"published", "unknown", "pending", "lost"}


# ----------------------------------------------------------------------------------------------------------
# HK1: hold
# ----------------------------------------------------------------------------------------------------------
@st.composite
def hk1_cases(draw):
    base = draw(word_sets(lo=3, hi=7))
    n_past = draw(st.integers(1, 2))
    pasts = []
    for _ in range(n_past):
        pasts.append((draw(render(base if not pasts else draw(variant_of(base)) or base)),
                      draw(st.sampled_from(PAST_STATUSES))))
    cands = []
    for _ in range(draw(st.integers(1, 4))):
        words = draw(st.one_of(st.just(base), variant_of(base), word_sets(POOL_B, lo=3, hi=6), word_sets(POOL_A, 3, 8)))
        cands.append(draw(render(words)))
    return pasts, cands


def test_HK1_a_repeat_of_a_posted_hook_is_not_offered_and_stays_ready():
    seen: Counter = Counter()

    @settings(max_examples=60, deadline=None, derandomize=True)
    @given(case=hk1_cases())
    def inner(case):
        pasts, cands = case
        with make_world() as w:
            for i, (hook, status) in enumerate(pasts):
                w.post(hook, "ig1", hours_ago=48 * (i + 2), status=status)
            ids = [w.add_clip(h, score=90.0 - i * 3) for i, h in enumerate(cands)]
            blocking = [h for h, s in pasts if s in BLOCKING]
            for cid, h in zip(ids, cands):
                held = any(ref_same_hook(h, p) for p in blocking)
                assert (cid in w.elig("ig1")) is (not held), (h, pasts)
                assert cid in w.elig("ig2"), "no other account posted anything: always offered"
                if held:
                    seen["held"] += 1
                else:
                    seen["offered"] += 1
                if not held and any(ref_same_hook(h, p) for p, s in pasts if s not in BLOCKING):
                    seen["failed_post_does_not_hold"] += 1
            picked = w.pick("ig1")
            expected_pool = {cid for cid, h in zip(ids, cands) if not any(ref_same_hook(h, p) for p in blocking)}
            assert (picked is None) is (not expected_pool)
            if picked is not None:
                assert picked in expected_pool
            if not expected_pool:
                seen["all_held"] += 1
            loop.scan_clips(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE), mark=True)
            loop.post_stage(w.conn, w.cfg, now=NOW, account_id="ig1", dry_run=True)
            assert all(w.status(cid) == "ready" for cid in ids), "a hold never changes the clip status"

    _run(seen, inner, held="a candidate held by the rule", offered="a candidate offered",
         failed_post_does_not_hold="a failed earlier post with a repeated hook that does not hold",
         all_held="an account with every candidate held")


# ----------------------------------------------------------------------------------------------------------
# HK3: fallthrough
# ----------------------------------------------------------------------------------------------------------
@st.composite
def hk3_cases(draw):
    base = draw(word_sets(lo=3, hi=7))
    past = draw(render(base))
    repeats = [draw(render(base)) for _ in range(draw(st.integers(1, 3)))]
    fresh = [draw(render(draw(word_sets(POOL_B, lo=3, hi=6)))) for _ in range(draw(st.integers(1, 3)))]
    return past, repeats, fresh


def test_HK3_top_repeat_falls_through_to_a_non_repeat():
    seen: Counter = Counter()

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(case=hk3_cases())
    def inner(case):
        past, repeats, fresh = case
        assert all(ref_same_hook(r, past) for r in repeats) and not any(ref_same_hook(f, past) for f in fresh)
        with make_world() as w:
            w.post(past, "ig1", hours_ago=72)
            rep_ids = [w.add_clip(h, score=99.0 - i) for i, h in enumerate(repeats)]
            fresh_ids = [w.add_clip(h, score=50.0 - i) for i, h in enumerate(fresh)]
            seen["top_is_repeat"] += 1
            assert w.pick("ig1") == fresh_ids[0], "the best ranked non-repeat is picked"
            res = w.dry("ig1")
            assert res["action"] == "would_post" and str(res["clip"]) == fresh_ids[0], res
            assert str(res["clip"]) not in rep_ids
            assert w.elig("ig1") == set(fresh_ids)
            for rid in rep_ids:
                assert w.status(rid) == "ready"
            if len(rep_ids) > 1:
                seen["several_repeats_on_top"] += 1
            if len(fresh_ids) > 1:
                seen["several_non_repeats"] += 1

    _run(seen, inner, top_is_repeat="the top ranked clip is a repeat",
         several_repeats_on_top="more than one repeat above the first non-repeat",
         several_non_repeats="more than one non-repeat to choose from")


# ----------------------------------------------------------------------------------------------------------
# HK-I: independence of accounts
# ----------------------------------------------------------------------------------------------------------
@st.composite
def hki_cases(draw):
    base = draw(word_sets(lo=3, hi=7))
    pasts = [draw(render(base))] + [draw(render(draw(word_sets(POOL_B, lo=3, hi=5)))) for _ in range(draw(st.integers(0, 2)))]
    cands = []
    for _ in range(draw(st.integers(1, 4))):
        words = draw(st.one_of(st.just(base), variant_of(base), word_sets(POOL_B, lo=3, hi=6)))
        cands.append(draw(render(words)))
    poster = draw(st.sampled_from(["ig1", "ig2"]))
    return pasts, cands, poster


def test_HK_I_posts_of_one_account_never_change_another_accounts_eligibility():
    seen: Counter = Counter()

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(case=hki_cases())
    def inner(case):
        pasts, cands, poster = case
        other = "ig2" if poster == "ig1" else "ig1"
        with make_world() as w:
            ids = [w.add_clip(h, score=90.0 - i * 3) for i, h in enumerate(cands)]
            before = {a: w.elig(a) for a in ("ig1", "ig2", "ig3")}
            picks_before = {a: w.pick(a) for a in ("ig1", "ig2", "ig3")}
            assert before[other] == set(ids) and before[poster] == set(ids)
            for i, hook in enumerate(pasts):
                w.post(hook, poster, hours_ago=48 * (i + 2))
            for acct in (other, "ig3"):
                assert w.elig(acct) == before[acct], f"posts of {poster} changed what {acct} is offered"
                assert w.pick(acct) == picks_before[acct]
            seen["checked_other_accounts"] += 1
            mine = w.elig(poster)
            expected = {cid for cid, h in zip(ids, cands) if not any(ref_same_hook(h, p) for p in pasts)}
            assert mine == expected
            if mine != before[poster]:
                seen["the_poster_itself_is_held"] += 1
            else:
                seen["the_poster_unaffected"] += 1

    _run(seen, inner, checked_other_accounts="other accounts compared before and after",
         the_poster_itself_is_held="a post that does hold something for the account that posted it",
         the_poster_unaffected="a case where nothing is held")


# ----------------------------------------------------------------------------------------------------------
# HK7 and Ruling 2: title fallback exempt on both sides; music lines compared inside a window of 5 posts;
# own lines compared against all posts of all time
# ----------------------------------------------------------------------------------------------------------
SCENARIOS = ["music_in_window", "music_edge_five", "music_edge_six", "music_old_only", "own_old", "own_old_music_only",
             "own_in_window", "fallback", "random"]


@st.composite
def hk7_cases(draw, scenario: str):
    """priors: newest first, list of (kind, line index); candidate: (kind, line index); texts: noisy line texts.

    Each scenario builds the situation a rule branch needs, so no situation depends on luck."""
    cand_line = draw(st.integers(0, 2))
    others = [i for i in range(3) if i != cand_line]
    n = draw(st.integers(6, 9))
    priors = [(draw(st.sampled_from(["own", "music"])), draw(st.sampled_from(others))) for _ in range(n)]
    cand_kind = "music" if scenario.startswith("music") else "own" if scenario.startswith("own") else "fallback"

    def put(pos: int, kind: str) -> None:
        priors[pos] = (kind, cand_line)

    if scenario == "music_in_window":
        put(draw(st.integers(0, 4)), draw(st.sampled_from(["own", "music"])))
    elif scenario == "music_edge_five":
        put(4, draw(st.sampled_from(["own", "music"])))
        put(draw(st.integers(5, n - 1)), draw(st.sampled_from(["own", "music"])))
    elif scenario == "music_edge_six":
        put(draw(st.integers(5, n - 1)), draw(st.sampled_from(["own", "music"])))
    elif scenario == "music_old_only":
        for pos in range(5, n):
            put(pos, draw(st.sampled_from(["own", "music"])))
    elif scenario == "own_old":
        put(draw(st.integers(5, n - 1)), "own")
    elif scenario == "own_old_music_only":
        put(draw(st.integers(5, n - 1)), "music")
    elif scenario == "own_in_window":
        put(draw(st.integers(0, 4)), "own")
    elif scenario == "random":
        cand_kind = draw(st.sampled_from(["own", "music", "fallback"]))
        priors = [(draw(st.sampled_from(["own", "music"])), draw(st.integers(0, 2))) for _ in range(draw(st.integers(0, 9)))]
    texts = [draw(render(LINES[i])) for i in range(3)]
    return priors, cand_kind, cand_line, texts


def _add(w: World, kind: str, text: str, *, post_hours: float | None = None, score: float = 80.0):
    kw = {}
    if kind == "music":
        kw["evidence"] = MODE_ONLY_EVIDENCE
    if kind == "fallback":
        text, kw["title"] = "", ""
    if post_hours is None:
        return w.add_clip(text, score=score, **kw)
    return w.post(text, "ig1", hours_ago=post_hours, **kw)


def test_HK7_title_fallback_exempt_music_in_window_own_for_all_time():
    seen: Counter = Counter()

    def inner_for(scenario: str):
        @settings(max_examples=20, deadline=None, derandomize=True)
        @given(case=hk7_cases(scenario))
        def inner(case):
            return check(case)

        return inner

    def check(case):
        from autoclip import requirements

        priors, cand_kind, cand_line, texts = case
        orig_blk = requirements.blocking
        requirements.blocking = lambda c, extra_text="", **kw: [k for k in orig_blk(c, extra_text, **kw) if k != "music_campaign"]
        try:
            with make_world(kind="music") as w:
                for pos, (kind, line) in enumerate(priors):
                    _add(w, kind, texts[line], post_hours=24.0 * (pos + 1))
                cand = _add(w, cand_kind, texts[cand_line])
                same_line = lambda line: line == cand_line  # noqa: E731
                if cand_kind == "fallback":
                    held = False
                elif cand_kind == "music":
                    held = any(same_line(line) for _k, line in priors[:WINDOW])
                else:
                    if any(k == "music" and same_line(line) for k, line in priors[:WINDOW]):
                        seen["skipped_ambiguous"] += 1
                        return
                    held = any(k == "own" and same_line(line) for k, line in priors)
                assert (cand in w.elig("ig1")) is (not held), (priors, cand_kind, cand_line)
                assert w.status(cand) == "ready"
                assert cand in w.elig("ig2"), "another account that posted nothing is offered every clip"
                if cand_kind == "fallback":
                    seen["fallback_offered"] += 1
                elif held:
                    seen[f"{cand_kind}_held"] += 1
                else:
                    seen[f"{cand_kind}_offered"] += 1
                if cand_kind == "music" and len(priors) > WINDOW and not held \
                        and any(same_line(line) for _k, line in priors[WINDOW:]):
                    seen["music_free_because_prior_left_the_window"] += 1
                if cand_kind == "music" and held and any(same_line(line) for _k, line in priors[WINDOW - 1:WINDOW]):
                    seen["music_held_at_position_five"] += 1
                if cand_kind == "own" and held and any(k == "own" and same_line(line) for k, line in priors[WINDOW:]):
                    seen["own_held_by_a_post_older_than_the_window"] += 1
                if cand_kind == "own" and not held and any(k == "music" and same_line(line) for k, line in priors[WINDOW:]):
                    seen["own_free_despite_old_music_prior"] += 1
        finally:
            requirements.blocking = orig_blk

    def inner():
        for scenario in SCENARIOS:  # every branch of the rule gets its own generated examples
            inner_for(scenario)()

    _run(seen, inner, fallback_offered="a fallback candidate offered", music_held="a music candidate held",
         music_offered="a music candidate offered", own_held="an own candidate held",
         own_offered="an own candidate offered",
         music_free_because_prior_left_the_window="a music candidate freed because its prior left the window",
         music_held_at_position_five="a music candidate held by the post at position 5",
         own_held_by_a_post_older_than_the_window="an own candidate held by a post older than the window",
         own_free_despite_old_music_prior="an own candidate free although an old music prior has its words")
