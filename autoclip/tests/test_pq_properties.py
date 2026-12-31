"""Post quality loop, property tests (docs/POST_QUALITY.md). One Hypothesis test per rule, named with its id.

Each model below is written from the rule text. Every example that needs a database makes its own.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

import pqkit as K
from pqkit import NOW, add_post, pq, reading, rec, rows, world

SEED = 20261230


def prop(n):
    def wrap(fn):
        return seed(SEED)(settings(max_examples=n, deadline=None, database=None,
                                   suppress_health_check=list(HealthCheck))(fn))
    return wrap


# ---- PQ1 -----------------------------------------------------------------------------------------------------
def window(h):
    if 48 <= h < 168:
        return 1
    if 168 <= h <= 1440:
        return 2
    return None


def body_of(outcome):
    return {"ok": reading(stayed=70, viewed=90), "error": {"error": "Studio unreachable"},
            "no_numbers": reading(shown=None),
            "few_views": {"views": 99}, "views_only": {"views": 100},
            "out_of_range": reading(stayed=150, viewed=1500, shown=None)}[outcome]


@prop(60)
@given(age=st.one_of(st.sampled_from([47, 48, 167, 168, 1440, 1441]), st.integers(1, 1600)),
       tries=st.lists(st.tuples(st.one_of(st.integers(1, 14), st.integers(1, 1500)),
                                st.sampled_from(["ok", "error", "no_numbers", "out_of_range",
                                                "few_views", "views_only"])),
                      max_size=6,
                      unique_by=lambda t: t[0]))
def test_PQ1_a_post_is_due_exactly_when_the_window_rule_says(age, tries):
    with world() as w:
        K.campaign(w.conn)
        pid = add_post(w.conn, age_h=age)
        made = [(ago, out) for ago, out in tries if ago < age]
        for ago, out in sorted(made, reverse=True):
            pq().record_read(w.conn, pid, body_of(out), NOW - timedelta(hours=ago))
        here = window(age)
        mine = [(ago, out) for ago, out in made if window(age - ago) == here]
        good = ("ok", "few_views")
        fails = [ago for ago, out in mine if out not in good]
        want = (here is not None and not any(out in good for _, out in mine) and len(fails) < 3
                and all(ago >= 6 for ago in fails))
        assert (pid in pq().due_reads(w.conn, w.cfg, NOW)) is want


@prop(20)
@given(ages=st.lists(st.integers(48, 1440), min_size=1, max_size=50, unique=True),
       done=st.lists(st.tuples(st.sampled_from([1, 2, 23, 25, 47]), st.booleans()), max_size=20))
def test_PQ1_newest_first_and_tries_of_the_last_24_hours_come_off_the_forty(ages, done):
    with world() as w:
        K.campaign(w.conn)
        recent = 0
        for ago, gave_up in done:  # posts already finished: one good read, or three failed tries
            old = add_post(w.conn, age_h=1000)
            if gave_up:
                for back, out in ((ago + 12, "error"), (ago + 6, "no_numbers"), (ago, "error")):
                    pq().record_read(w.conn, old, body_of(out), NOW - timedelta(hours=back))
                    recent += back < 24
            else:
                pq().record_read(w.conn, old, body_of("ok"), NOW - timedelta(hours=ago))
                recent += ago < 24
        ids = {add_post(w.conn, age_h=a): a for a in ages}
        want = sorted(ids, key=ids.get)[:max(0, 40 - recent)]
        assert pq().due_reads(w.conn, w.cfg, NOW) == want


# ---- PQ2 -----------------------------------------------------------------------------------------------------
number = st.one_of(st.none(), st.integers(-50, 1100), st.sampled_from([0, 100, 101, 1000, 1001]))


@prop(60)
@given(shown=st.one_of(st.none(), st.integers(0, 10**7)), stayed=number, viewed=number,
       avg=st.one_of(st.none(), st.integers(0, 600)), seen=st.one_of(st.none(), st.integers(0, 10**7)),
       leave_out=st.booleans())
def test_PQ2_only_numbers_that_were_read_and_are_in_range_are_stored(shown, stayed, viewed, avg, seen, leave_out):
    with world() as w:
        K.campaign(w.conn)
        pid = add_post(w.conn, duration=0.0)  # no length, so nothing can be worked out
        body = {"shown": shown, "stayed_pct": stayed, "avg_viewed_pct": viewed, "avg_view_s": avg, "views": seen}
        if leave_out:
            body = {k: v for k, v in body.items() if v is not None}
        pq().record_read(w.conn, pid, body, NOW)
        r = rows(w.conn, pid)[0]
        assert r["shown"] == shown and r["avg_view_s"] == avg and r["views"] == seen
        assert r["stayed_pct"] == (stayed if stayed is not None and 0 <= stayed <= 100 else None)
        assert r["avg_viewed_pct"] == (viewed if viewed is not None and 0 <= viewed <= 1000 else None)


@prop(60)
@given(duration=st.one_of(st.just(0), st.integers(1, 90)), avg=st.one_of(st.none(), st.integers(0, 600)),
       given_pct=st.one_of(st.none(), st.integers(0, 1100)))
def test_PQ2_average_viewed_comes_from_the_page_or_the_clip_length(duration, avg, given_pct):
    with world() as w:
        K.campaign(w.conn)
        pid = add_post(w.conn, duration=float(duration))
        rec(w.conn, pid, stayed=80, viewed=given_pct, avg_view_s=avg)
        want = given_pct
        if want is None and avg is not None and duration > 0:
            want = 100 * avg / duration
        if want is not None and want > 1000:
            want = None
        got = rows(w.conn, pid)[0]["avg_viewed_pct"]
        assert got is None if want is None else got == pytest.approx(want, abs=1e-6)


# ---- PQ3 -----------------------------------------------------------------------------------------------------
def too_little(shown, views, stayed, viewed):
    if shown is not None and shown < 100:
        return True
    if shown is None and views is not None and views < 100:
        return True
    return stayed is None and viewed is None


def model_diagnosis(shown, stayed, viewed, curve, views=None):
    """`curve` is a list of values, one per second from second 0."""
    if too_little(shown, views, stayed, viewed):
        return "not_enough_data", None
    if stayed is not None and stayed < 70:
        return "hook", None
    if curve:
        last = len(curve) - 1
        usual = 3 * (curve[0] - curve[-1]) / last
        falls = {s: curve[s] - curve[s + 3] for s in range(3, last - 2)}
        drops = {s: f for s, f in falls.items() if f >= 15 and f >= 2 * usual - 1e-9}
        if drops:
            worst = max(drops.values())
            return "drop", max(s for s, f in drops.items() if f == worst)
    if viewed is not None and viewed < 70:
        return "pacing", None
    return "good", None


# mostly quiet seconds with a few steep ones, or a clip that loses a lot every second (no drop)
quiet = st.lists(st.sampled_from([0, 0, 0, 1, 2, 4, 5, 8, 14, 15]), min_size=8, max_size=40)
steep = st.lists(st.sampled_from([4, 5, 6, 7]), min_size=8, max_size=40)


def to_curve(start, drops):
    out, level = [], start
    for d in drops:
        out.append(level)
        level = max(0, level - d)
    return out + [level]


@prop(500)
@given(shown=st.one_of(st.none(), st.integers(0, 300)),
       views=st.one_of(st.none(), st.integers(0, 300), st.sampled_from([4, 99, 100])),
       stayed=st.one_of(st.none(), st.integers(55, 100), st.sampled_from([69, 70])),
       viewed=st.one_of(st.none(), st.integers(40, 130), st.sampled_from([69, 70])),
       curve=st.one_of(st.none(), st.builds(to_curve, st.sampled_from([100, 130, 180, 400]),
                                            st.one_of(quiet, steep))))
def test_PQ3_the_first_matching_diagnosis_wins(shown, views, stayed, viewed, curve):
    code, second = model_diagnosis(shown, stayed, viewed, curve, views)
    got = pq().diagnose(reading(stayed=stayed, viewed=viewed, shown=shown, views=views, curve=curve),
                        len(curve) - 1 if curve else 30)
    assert got["code"] == code
    assert got["second"] == second
    assert isinstance(got["text"], str) and got["text"].strip() and "\n" not in got["text"]
    if code == "hook":
        assert str(stayed) in got["text"]
    if code == "pacing":
        assert str(viewed) in got["text"]


# ---- PQ4 -----------------------------------------------------------------------------------------------------
other = st.tuples(st.one_of(st.none(), st.integers(0, 40)),  # views (small range: ties happen)
                  st.sampled_from([5, 300, 900, 1400, 1480, 2000]),  # hours before now
                  st.sampled_from(["yt1", "yt1", "yt1", "yt2"]), st.booleans())  # account, warm-up


@prop(60)
@given(age=st.sampled_from([24, 47, 48, 100, 600]), stayed=st.one_of(st.none(), st.integers(0, 100)),
       viewed=st.one_of(st.none(), st.integers(0, 250)), views=st.one_of(st.none(), st.integers(0, 40)),
       others=st.lists(other, max_size=14), shown=st.sampled_from([None, None, 50, 5000]),
       seen=st.sampled_from([None, 4, 99, 100, 5000]))
def test_PQ4_quality_is_the_weighted_mean_of_the_known_parts(age, stayed, viewed, views, others, shown, seen):
    with world() as w:
        K.campaign(w.conn)
        pid = add_post(w.conn, age_h=age, views=views)
        for v, ago, acct, warm in others:
            add_post(w.conn, account=acct, age_h=ago, views=v, warmup=warm)
        rec(w.conn, pid, stayed=stayed, viewed=viewed, shown=shown, views=seen)
        parts = []
        if too_little(shown, seen, stayed, viewed):
            stayed = viewed = None  # only the rank by views is left
        if stayed is not None:
            parts.append((0.5, min(1, stayed / 70)))
        if viewed is not None:
            parts.append((0.3, min(1, viewed / 100)))
        pool = [v for v, ago, acct, warm in others if acct == "yt1" and not warm and v is not None and ago <= 1440]
        if views is not None and len(pool) >= 5:
            parts.append((0.2, (sum(v < views for v in pool) + 0.5 * sum(v == views for v in pool)) / len(pool)))
        got = pq().quality(w.conn, pid, NOW)
        if age < 48 or not parts:
            assert got is None
        else:
            assert got == pytest.approx(sum(a * b for a, b in parts) / sum(a for a, _ in parts), abs=1e-6)
            assert 0 <= got <= 1


# ---- PQ5 -----------------------------------------------------------------------------------------------------
@prop(30)
@given(posts=st.lists(st.tuples(st.sampled_from([None, "bold_claim", "curiosity_gap", "relatable_pain"]),
                                st.sampled_from([None, "beast", "classic", "minimal"]), st.booleans()),
                      min_size=1, max_size=12))
def test_PQ5_no_trait_is_ever_invented(posts):
    from autoclip import rsi_loop

    with world() as w:
        K.campaign(w.conn)
        want = {}
        for hook, caption, paid in posts:
            pid = add_post(w.conn, hook=hook, caption=caption, views=100)
            want[pid] = (hook, caption)
        got = {t["post_id"]: (t.get("hook_archetype") or None, t.get("caption_preset") or None)
               for traces in rsi_loop.collect_traces(w.conn, w.cfg).values() for t in traces}
        assert got == want


# ---- PQ6 -----------------------------------------------------------------------------------------------------
HOOKS = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")


@prop(30)
@given(counts=st.tuples(st.sampled_from([7, 8, 12, 20]), st.sampled_from([0, 7, 8, 12]), st.sampled_from([0, 7])),
       quality=st.tuples(st.integers(0, 70), st.integers(0, 70), st.integers(0, 70)))
def test_PQ6_a_choice_moves_only_on_enough_evidence_and_keeps_every_value(counts, quality):
    from autoclip import learn

    with world() as w:
        K.campaign(w.conn)
        for hook, n, stayed in zip(HOOKS, counts, quality):
            for i in range(n):
                pid = add_post(w.conn, age_h=100 + i, hook=hook)
                rec(w.conn, pid, stayed=stayed, viewed=stayed)
        res = learn.update(w.conn, w.cfg, NOW)
        assert "error" not in res, res
        pool = learn.option_overrides(w.conn, w.cfg, platform="youtube").get("hook_archetypes")
        if sum(n >= 8 for n in counts) < 2:
            assert pool is None
        elif pool is not None:
            assert all(pool.count(h) / len(pool) >= 0.10 for h in HOOKS), pool


# ---- PQ7 -----------------------------------------------------------------------------------------------------
CHOICE = ("bold_claim", "curiosity_gap", "relatable_pain", "visual_shock")


@prop(40)
@given(history=st.lists(st.tuples(st.sampled_from(CHOICE), st.integers(0, 70)), max_size=25),
       clips=st.lists(st.sampled_from(CHOICE), min_size=1, max_size=7))
def test_PQ7_the_clips_come_back_all_of_them_best_first(history, clips):
    with world() as w:
        K.campaign(w.conn)
        by_hook: dict[str, list[float]] = {}
        for i, (hook, stayed) in enumerate(history):
            pid = add_post(w.conn, age_h=100 + i, hook=hook)
            rec(w.conn, pid, stayed=stayed, viewed=None)
            by_hook.setdefault(hook, []).append(stayed / 70)
        everything = [q for qs in by_hook.values() for q in qs]
        mean = statistics.fmean(everything) if everything else 0.5

        # caption, length and title are the same on every post and clip, so they add the same to every
        # prediction: only the hook decides the order
        def predicted(hook):
            qs = by_hook.get(hook, [])
            return (sum(qs) + 5 * mean) / (len(qs) + 5)

        # two different hooks that predict (nearly) the same are left out: float noise would decide the order
        used = sorted({predicted(h) for h in set(clips)})
        near = any(b - a < 1e-6 for a, b in zip(used, used[1:]))
        level = [h for h in set(clips) if by_hook.get(h)]
        clash = len({round(predicted(h), 9) for h in level}) < len(level)
        made = [K.clip_record(w.conn, f"c{i}", hook=h) for i, h in enumerate(clips)]
        got = [c.id for c in pq().choose(w.conn, w.cfg, "yt1", list(made), NOW)]
        assert sorted(got) == sorted(c.id for c in made)
        if not near and not clash:
            order = sorted(range(len(clips)), key=lambda i: (-predicted(clips[i]), i))
            assert got == [f"c{i}" for i in order]


# ---- PQ8 -----------------------------------------------------------------------------------------------------
followers = st.one_of(st.none(), st.integers(0, 20_000), st.sampled_from([10_000, 10_001, 2_000_000]))
views = st.one_of(st.integers(0, 6_000_000), st.sampled_from([999_999, 1_000_000]))


@prop(60)
@given(refs=st.lists(st.tuples(followers, views), max_size=8))
def test_PQ8_outliers_are_known_small_channels_with_a_million_views_and_come_first(refs):
    from autoclip import research
    from autoclip.research import store

    with world() as w:
        K.campaign(w.conn)
        made = [K.reference(f, v, name=f"r{i}", score=float(50 - i)) for i, (f, v) in enumerate(refs)]
        big = {i for i, (f, v) in enumerate(refs) if f is not None and f <= 10_000 and v >= 1_000_000}
        got = pq().outliers(made)
        assert {r.id for r in got} == {f"id-r{i}" for i in big}
        assert [r.metrics["views"] for r in got] == sorted((refs[i][1] for i in big), reverse=True)
        for r in made:
            store.upsert(w.conn, r, NOW, "run-1")
        offered = research.reference_hooks(w.conn, "cr-1", limit=len(made))
        assert set(offered[:len(big)]) == {f"r{i}" for i in big}
        assert [refs[int(title[1:])][1] for title in offered[:len(big)]] == sorted((refs[i][1] for i in big),
                                                                                  reverse=True)
        assert offered[len(big):] == [f"r{i}" for i in range(len(refs)) if i not in big]  # scores fall with i


# ---- PQ10 ----------------------------------------------------------------------------------------------------
@prop(30)
@given(reads=st.lists(st.tuples(st.integers(1, 100), st.integers(1, 200)), min_size=1, max_size=9))
def test_PQ10_the_summary_counts_and_medians_match_the_readings(reads):
    with world() as w:
        K.campaign(w.conn)
        codes: dict[str, int] = {}
        for i, (stayed, viewed) in enumerate(reads):
            pid = add_post(w.conn, age_h=100 + i)
            rec(w.conn, pid, stayed=stayed, viewed=viewed)
            code = model_diagnosis(5000, stayed, viewed, None)[0]
            codes[code] = codes.get(code, 0) + 1
        a = pq().summary(w.conn, w.cfg, NOW)["accounts"]["yt1"]
        assert a["posts_read"] == len(reads)
        assert {k: v for k, v in a["diagnoses"].items() if v} == codes
        stayed, viewed = zip(*reads)
        assert a["median_stayed_pct"] == pytest.approx(statistics.median(stayed), abs=0.051)
        assert a["median_avg_viewed_pct"] == pytest.approx(statistics.median(viewed), abs=0.051)
        if len(reads) < 8:
            assert a["best"] is None and a["weakest"] is None and "not enough data" in a["note"]
