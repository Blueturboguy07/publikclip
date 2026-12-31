"""PQ3 to PQ10, every defined quantity, compared with the second implementation in pqref.py."""
from __future__ import annotations

import dataclasses
import json
from datetime import timedelta

import pytest
from hypothesis import given, strategies as st

import pqkit as K
import pqref as R
from pqkit import NOW, add_post, pq, world
from test_pq_layout import prop

_WHERE = {"yt1": "youtube", "yt2": "youtube", "ig1": "instagram"}


def post(account="yt1", age_h=240.0, *, reads=(), views=(), hook="bold_claim", caption="beast", duration=32.0,
         title="He left", layout="", status="published", warmup=False):
    return {"account": account, "platform": _WHERE[account], "age_h": float(age_h), "reads": list(reads),
            "views": list(views), "hook": hook, "caption": caption, "duration": duration, "title": title,
            "layout": layout, "status": status, "warmup": warmup}


def put(conn, p):
    """Store one post of the second implementation's shape through the public way in."""
    pid = add_post(conn, account=p["account"], platform=p["platform"], age_h=p["age_h"], status=p["status"],
                   warmup=p["warmup"], hook=p["hook"], caption=p["caption"], duration=p["duration"], title=p["title"],
                   views=p["views"] or None)
    if p["layout"]:
        cid = conn.execute("SELECT clip_id FROM posts WHERE id=?", (pid,)).fetchone()[0]
        conn.execute("UPDATE clips SET json=json_set(json,'$.layout',?) WHERE id=?", (p["layout"], cid))
        conn.commit()
    for ago, reading in p["reads"]:
        pq().record_read(conn, pid, dict(reading), NOW - timedelta(hours=ago))
    return pid


def known(**fields):
    return {k: v for k, v in fields.items() if v is not None}


# ---- PQ3 diagnosis -----------------------------------------------------------------------------------------------
curves = st.lists(st.tuples(st.sampled_from([0.5, 1, 1, 1, 1.5, 2, 4]), st.integers(0, 28).map(lambda v: v * 5)),
                  min_size=0, max_size=14)


@st.composite
def readings(draw):
    t, curve = 0.0, []
    for step, value in draw(curves):
        curve.append([t, float(value)])
        t += step
    if draw(st.booleans()):  # mostly falling, as real curves do
        curve = [[s, v] for (s, _), (_, v) in zip(curve, sorted(curve, key=lambda c: -c[1]))]
    return known(shown=draw(st.sampled_from([None, None, 99, 100, 5000])),
                 views=draw(st.sampled_from([None, None, 99, 100, 4000])),
                 stayed_pct=draw(st.sampled_from([None, 0, 69.5, 70, 71, 100])),
                 avg_viewed_pct=draw(st.sampled_from([None, 0, 69.5, 70, 140])), curve=curve or None)


@prop(1200)
@given(r=readings(), duration=st.sampled_from([0, 12, 32.0, 60]))
def test_PQ3_property_the_diagnosis_is_the_second_implementations(r, duration):
    got = pq().diagnose(dict(r), duration)
    code, second = R.diagnose(r)
    assert (got["code"], got["second"]) == (code, second)
    if code == "hook":
        assert f"{r['stayed_pct']:g}" in got["text"]
    if code == "pacing":
        assert f"{r['avg_viewed_pct']:g}" in got["text"]
    if code == "drop":
        assert str(second) in got["text"]


def cliff(*points):
    return {"shown": 5000, "stayed_pct": 90, "avg_viewed_pct": 90, "curve": [list(p) for p in points]}


@pytest.mark.parametrize("reading", [
    cliff((0, 100), (1, 60), (4, 60), (10, 60)),  # falls only before second 3
    cliff((0, 100), (3, 100), (4, 70), (20, 70)),  # starts exactly at second 3 or just before
    cliff((0, 100), (6, 100), (8, 60), (30, 60)),  # two second cliff: several spans tie, the latest wins
    cliff((0, 100), (5, 100), (6, 80), (12, 80), (13, 50), (20, 50)),  # the later fall is steeper
    cliff((0, 100), (5, 100), (6, 60), (12, 60), (13, 40), (20, 40)),  # the earlier fall is steeper
    cliff((0, 100), (10, 100), (11, 85), (30, 85)),  # exactly 15
    cliff((0, 130), (10, 10)),  # steady: 36 in 3 s, but the clip's own average
    cliff((0, 100), (20, 100), (21, 80)),  # the fall sits at the very end
    cliff((2.5, 100), (7.5, 100), (9.5, 60), (20.5, 60)),  # samples between whole seconds
])
def test_PQ3_drop_cases(reading):
    got = pq().diagnose(dict(reading), 40.0)
    assert (got["code"], got["second"]) == R.diagnose(reading)


# ---- PQ4 quality -------------------------------------------------------------------------------------------------
@st.composite
def read_fields(draw):
    if draw(st.sampled_from([False, False, False, True])):
        return {"error": "no page"}
    return known(stayed_pct=draw(st.sampled_from([None, 7, 35, 70, 90])),
                 avg_viewed_pct=draw(st.sampled_from([None, None, 30, 50, 100, 130])),
                 avg_view_s=draw(st.sampled_from([None, None, 8.0, 16.0, 40.0])),
                 shown=draw(st.sampled_from([None, None, None, 40, 5000])),
                 views=draw(st.sampled_from([None, None, None, 40, 900])))


@st.composite
def ranked_posts(draw, account, scale, n):
    out = []
    for _ in range(n):
        age = draw(st.sampled_from([10, 47, 49, 200, 700, 1300, 1420, 1500, 2500]))
        steps = draw(st.lists(st.integers(0, 6), max_size=3))
        views = [(1.0 + k, v * scale) for k, v in enumerate(steps) if 1 + k < age]
        reads = [(ago, draw(read_fields()))
                 for ago in draw(st.lists(st.integers(1, 9), max_size=3, unique=True))]
        out.append(post(account, age, views=views, reads=reads,
                        status=draw(st.sampled_from(["published"] * 9 + ["failed"])),
                        warmup=draw(st.sampled_from([False] * 9 + [True]))))
    return out


@prop(150)
@given(data=st.data(), n1=st.integers(0, 12), n2=st.integers(0, 9), n3=st.integers(0, 6))
def test_PQ4_property_q_is_the_second_implementations(data, n1, n2, n3):
    posts = (data.draw(ranked_posts("yt1", 10, n1)) + data.draw(ranked_posts("yt2", 1000, n2))
             + data.draw(ranked_posts("ig1", 3, n3)))
    with world() as w:
        K.campaign(w.conn)
        ids = [put(w.conn, p) for p in posts]
        for i, (pid, p) in enumerate(zip(ids, posts)):
            if not R.in_p(p):
                continue
            want = R.quality(posts, i)
            got = pq().quality(w.conn, pid, NOW)
            assert (got is None) is (want is None), (p, got, want)
            if want is not None:
                assert got == pytest.approx(want), p


def _others(account, views, age=300):
    return [post(account, age + i, views=[(1.0, v)]) for i, v in enumerate(views)]


_GOOD = {"stayed_pct": 35, "avg_viewed_pct": 50}


@pytest.mark.parametrize("target, others", [
    (post(views=[(1.0, 50)], reads=[(2, _GOOD)]), _others("yt1", [1, 2, 50, 80, 90]) + _others("yt2", [9000] * 8)),
    (post(views=[(1.0, 50)], reads=[(2, _GOOD)]), _others("yt1", [50, 50, 50, 50, 50])),
    (post(views=[(1.0, 50)], reads=[(2, _GOOD)]), _others("yt1", [1, 2, 3, 4])),
    (post(views=[(1.0, 50)], reads=[(2, _GOOD)]), _others("yt1", [1, 2, 3, 4, 5]) + _others("yt1", [99] * 6, age=1500)),
    (post(views=[(1.0, 90), (2.0, 5)], reads=[(2, _GOOD)]), _others("yt1", [10, 20, 30, 40, 50])),
    (post(reads=[(2, {"stayed_pct": 70}), (9, {"avg_viewed_pct": 10})]), []),  # the newer one was recorded first
    (post(reads=[(9, {"avg_viewed_pct": 10}), (2, {"stayed_pct": 35})]), []),
    (post(views=[(1.0, 50)], reads=[(2, {"stayed_pct": 7, "views": 40})]), _others("yt1", [1, 2, 3, 4, 90])),
    (post(reads=[(2, {"avg_view_s": 16.0, "avg_viewed_pct": 90})]), []),
], ids=["own-account", "all-ties", "four-others", "older-than-60-days", "latest-views", "latest-read-only",
        "latest-read-not-merged", "too-few-views", "given-average-wins"])
def test_PQ4_one_quantity_at_a_time(target, others):
    posts = [target, *others]
    with world() as w:
        K.campaign(w.conn)
        ids = [put(w.conn, p) for p in posts]
        assert pq().quality(w.conn, ids[0], NOW) == pytest.approx(R.quality(posts, 0))


# ---- PQ5, PQ6 shares ---------------------------------------------------------------------------------------------
groups_st = st.dictionaries(st.sampled_from(["a", "b", "c", "d", "e", "f", "g"]),
                            st.sampled_from([0, 1, 7, 8, 9, 30]).flatmap(
                                lambda n: st.lists(st.sampled_from([0.0, 0.1, 0.35, 0.5, 0.9, 1.0]), min_size=n,
                                                   max_size=n)), max_size=6)


@prop(500)
@given(groups=groups_st, values=st.lists(st.sampled_from(["a", "b", "c", "d", "e", "f", "g"]), max_size=7, unique=True))
def test_PQ6_property_shares_are_the_second_implementations(groups, values):
    got = pq().shares({k: list(v) for k, v in groups.items()}, tuple(values))
    want = R.shares(groups, values)
    assert (got is None) is (want is None)
    if want is not None:
        assert got == pytest.approx(want)


TITLES = ["He left", "Why he left", "Did he leave?", ""]


@st.composite
def cohorts(draw, lo=2, hi=6):
    """Groups of alike posts, on several accounts and both platforms, of unequal sizes."""
    out = []
    for _ in range(draw(st.integers(lo, hi))):
        account = draw(st.sampled_from(["yt1", "yt1", "yt2", "ig1"]))
        n = draw(st.sampled_from([1, 3, 7, 8, 9, 14]))
        fields = dict(hook=draw(st.sampled_from([*R.HOOKS[:3], None, "made_up"])),
                      caption=draw(st.sampled_from([*R.CAPTIONS[:2], None])),
                      duration=draw(st.sampled_from([20.0, 35.0, 60.0])),
                      title=draw(st.sampled_from(TITLES)),
                      layout=draw(st.sampled_from(["", *R.LAYOUTS])))
        level = draw(st.sampled_from([7, 28, 49, 70]))
        for i in range(n):
            reads = [(3, {"stayed_pct": level - (i % 3), "avg_viewed_pct": level + (i % 5)})]
            out.append(post(account, 120 + len(out) * 0.25, reads=reads, **fields))
    return out


def fill(w, posts):
    K.campaign(w.conn)
    return [put(w.conn, p) for p in posts]


def engine_and_rule(posts):
    """(platform, option key, values, what the engine got or None, the rule's shares or None) for each choice."""
    from autoclip import learn

    with world() as w:
        fill(w, posts)
        for platform in ("youtube", "instagram"):
            opts = learn.option_overrides(w.conn, w.cfg, platform=platform, now=NOW)
            for trait, key, values in (("hook_archetype", "hook_archetypes", R.HOOKS),
                                       ("caption_preset", "caption_presets", R.CAPTIONS),
                                       ("length_bucket", "bucket_weights", R.BUCKETS)):
                want = R.shares(R.groups(posts, trait, lambda p: p["platform"] == platform), values)
                yield platform, key, values, opts.get(key), want


@prop(40)
@given(posts=cohorts())
def test_PQ6_property_each_platform_moves_only_when_proven_and_keeps_the_floor_and_the_order(posts):
    for platform, key, values, got, want in engine_and_rule(posts):
        assert (got is not None) is (want is not None), (platform, key)
        if want is None:
            continue
        if key == "bucket_weights":
            assert {k: v / sum(got.values()) for k, v in got.items()} == pytest.approx(want)
            continue
        for value in values:
            assert got.count(value) / len(got) >= min(0.10, 1 / (2 * len(values))) - 1e-9
        for a in values:
            for b in values:
                if want[a] > want[b] + 1e-9:
                    assert got.count(a) >= got.count(b), (a, b, want)


@prop(40)
@given(posts=cohorts())
def test_PQ6_property_the_fraction_of_the_pool_is_the_share(posts):
    """Ruling: a share is the fraction of the weights or of the pool the engine receives. One slot of rounding."""
    for platform, key, values, got, want in engine_and_rule(posts):
        if want is None or got is None or key == "bucket_weights":
            continue
        for value in values:
            assert abs(got.count(value) / len(got) - want[value]) <= 1 / len(got) + 1e-9, (platform, key, value, want)


@prop(120)
@given(posts=cohorts())
def test_PQ6_property_no_value_stands_next_to_itself_in_the_pool(posts):
    """The pool is used as a ring, so last and first are neighbours. Only a value holding more than half may repeat."""
    for platform, key, values, got, want in engine_and_rule(posts):
        if got is None or key == "bucket_weights":
            continue
        for i, value in enumerate(got):
            if value == got[i - 1]:
                assert 2 * got.count(value) > len(got), (platform, key, i, got)


def test_PQ6_without_a_platform_the_quality_posts_change_nothing():
    from autoclip import learn

    with world() as w:
        fill(w, [post("yt1", 200 + i, hook=h, reads=[(3, {"stayed_pct": s})])
                 for h, s in (("bold_claim", 70), ("curiosity_gap", 7)) for i in range(9)])
        assert learn.option_overrides(w.conn, w.cfg, platform="youtube", now=NOW).get("hook_archetypes")
        assert "hook_archetypes" not in learn.option_overrides(w.conn, w.cfg, now=NOW)


# ---- PQ7 order ---------------------------------------------------------------------------------------------------
clip_st = st.fixed_dictionaries({
    "hook": st.sampled_from([*R.HOOKS, "", "made_up"]), "caption": st.sampled_from([*R.CAPTIONS[:3], ""]),
    "duration": st.sampled_from([0.0, 20.0, 35.0, 60.0]), "title": st.sampled_from(TITLES),
    "layout": st.sampled_from(["", *R.LAYOUTS]), "score": st.integers(0, 100)})


def check_order(w, posts, clips, account):
    from autoclip.types import ClipRecord

    given_ = [ClipRecord(id=f"c{i}", campaign_id="cr-1", source_sha256=f"s{i}", path=f"/nowhere/c{i}.mp4",
                         duration_s=c["duration"], score=float(c["score"]), hook_archetype=c["hook"],
                         caption_preset=c["caption"], title=c["title"], layout=c["layout"])
              for i, c in enumerate(clips)]
    got = [int(c.id[1:]) for c in pq().choose(w.conn, w.cfg, account, list(given_), NOW)]
    pred = R.predictions(posts, account, "youtube", clips)
    want = sorted(range(len(clips)), key=lambda i: (-round(pred[i], 9), i))
    assert got == want, [round(x, 6) for x in pred]


@prop(120)
@given(posts=cohorts(), clips=st.lists(clip_st, min_size=2, max_size=7), account=st.sampled_from(["yt1", "yt2"]))
def test_PQ7_property_the_order_is_the_second_implementations(posts, clips, account):
    with world() as w:
        fill(w, posts)
        check_order(w, posts, clips, account)


def clip(hook="", caption="", duration=0.0, title="", layout="", score=50):
    return {"hook": hook, "caption": caption, "duration": duration, "title": title, "layout": layout, "score": score}


def alike(account, n, level, **fields):
    fields = {"hook": None, "caption": None, "duration": 0.0, "title": "", **fields}
    return [post(account, 120 + i, reads=[(3, {"stayed_pct": level})], **fields) for i in range(n)]


@pytest.mark.parametrize("posts, clips, account", [
    # the account's own mean, not the platform's, pulls a thin value: a weak account against a strong one
    (alike("yt1", 10, 7, hook="visual_shock") + alike("yt2", 2, 35, hook="bold_claim")
     + alike("yt2", 30, 70, hook="curiosity_gap"),
     [clip("relatable_pain"), clip("bold_claim")], "yt1"),
    # a value never tried counts as the mean and is not left out of the clip's average
    (alike("yt1", 9, 7, hook="visual_shock") + alike("yt1", 9, 70, hook="bold_claim"),
     [clip("bold_claim", "beast"), clip("bold_claim")], "yt1"),
    # no traits at all: the mean, between a good and a bad clip
    (alike("yt1", 9, 7, hook="visual_shock") + alike("yt1", 9, 70, hook="bold_claim"),
     [clip("visual_shock"), clip(), clip("bold_claim")], "yt1"),
    # another platform does not count
    (alike("ig1", 20, 70, hook="visual_shock") + alike("yt1", 9, 7, hook="visual_shock")
     + alike("yt1", 9, 35, hook="bold_claim"), [clip("visual_shock"), clip("bold_claim")], "yt1"),
    # equal predictions keep the given order, not the score
    (alike("yt1", 9, 35, hook="bold_claim"), [clip("bold_claim", score=1), clip("bold_claim", score=99)], "yt1"),
], ids=["own-mean", "untried-value", "no-traits", "platform", "ties"])
def test_PQ7_one_quantity_at_a_time(posts, clips, account):
    with world() as w:
        fill(w, posts)
        check_order(w, posts, clips, account)


# ---- PQ8, PQ9 ----------------------------------------------------------------------------------------------------
def test_PQ8_no_followers_is_known_and_absent_is_unknown():
    refs = [K.reference(0, 2_000_000, name="nobody"), K.reference(None, 3_000_000, name="unknown"),
            K.reference(10, None, name="unread")]
    assert [r.title for r in pq().outliers(refs)] == ["nobody"]


@pytest.mark.parametrize("title", [
    "   ", "He left?   ", "Wait... he left", "He left.", "He stayed, but.", "Then?", "He left...?", "Nothing UNTIL now",
    "A butterfly showed thence", "Somehow anyhow whyever", "He left…", "BEFORE: the deal", "He left ?!",
])
def test_PQ9_title_kind_edges(title):
    assert pq().title_kind(title) == R.title_kind(title)


# ---- PQ10 summary ------------------------------------------------------------------------------------------------
def check_summary(w, posts, ids):
    got = pq().summary(w.conn, w.cfg, NOW)["accounts"]
    for account in ("yt1", "yt2"):
        want = R.account_summary(list(zip(ids, posts)), account)
        a = got[account]
        assert a["posts_read"] == want["posts_read"]
        for key in ("median_stayed_pct", "median_avg_viewed_pct"):
            assert a[key] == (None if want[key] is None else pytest.approx(want[key])), (account, key)
        assert a["diagnoses"] == want["diagnoses"]
        assert [(r["post_id"], r["code"], r["second"]) for r in a["recent"]] == want["recent"]
        proven = want["proven"]
        assert ("not enough data" in a["note"]) is (not proven)
        for key, pick in (("best", max), ("weakest", min)):
            if not proven:
                assert a[key] is None
                continue
            named = (a[key]["trait"], a[key]["value"])
            assert named in proven, (account, key, a[key])
            assert a[key]["posts"] == proven[named][0]
            assert a[key]["quality"] == pytest.approx(proven[named][1])
            assert proven[named][1] == pytest.approx(pick(q for _n, q in proven.values()))


@prop(40)
@given(posts=cohorts(), data=st.data())
def test_PQ10_property_the_summary_is_the_second_implementations(posts, data):
    for p in posts:
        extra = data.draw(st.lists(st.tuples(st.sampled_from([1, 5, 8]), read_fields()), max_size=2,
                                   unique_by=lambda r: r[0]))
        if data.draw(st.integers(0, 9)) == 0:
            p["reads"] = []
        p["reads"] += extra
    with world() as w:
        check_summary(w, posts, fill(w, posts))


def test_PQ10_one_post_read_several_times_counts_once_with_its_latest_reading():
    posts = [post("yt1", 100 + i, hook=None, caption=None, reads=r) for i, r in enumerate([
        [(2, {"stayed_pct": 10}), (9, {"stayed_pct": 90, "avg_viewed_pct": 90})],
        [(9, {"stayed_pct": 90}), (2, {"avg_viewed_pct": 40})],
        [(5, {"stayed_pct": 80, "avg_viewed_pct": 100}), (1, {"error": "no page"})],
        [(5, {"error": "no page"})],
        [(3, {"stayed_pct": 20})],
    ])] + [post("yt2", 100 + i, reads=[(3, {"stayed_pct": 100})]) for i in range(3)]
    with world() as w:
        check_summary(w, posts, fill(w, posts))


def test_PQ10_the_eight_posts_need_a_quality():
    posts = alike("yt1", 7, 70, hook="bold_claim") + [
        post("yt1", 20, hook="bold_claim", caption=None, duration=0.0, title="", reads=[(3, {"stayed_pct": 70})])]
    with world() as w:
        check_summary(w, posts, fill(w, posts))
