"""Rule CR17 (docs/INVARIANTS.md): faked engagement is our conduct, not something a video shows.

Written from CR17 and the public contract `clipsterbrief.checklist`, `clipsterbrief.blocking_row`,
`briefjudge.checklist/guidance/review`. No network, no real browser.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import briefjudge, clipsterbrief, db
from conftest import make_campaign
from test_clipster_brief import CAMP_ID_A, _fresh_env, _install_mock_llm_for_briefjudge

SNAPDUB_LINE = "No bought views, bots or engagement groups"

PROPERTY = dict(max_examples=150, deadline=None, database=None,
                suppress_health_check=[HealthCheck.too_slow])


def _camp(rows):
    snap = clipsterbrief.snapshot([clipsterbrief.row(kind, text) for kind, text in rows], complete=True)
    return make_campaign(id=CAMP_ID_A, source="clipster", platforms=["instagram", "youtube"],
                         cpm_by_platform={"instagram": 2.0, "youtube": 2.0}, min_views=0,
                         score_factors={"clipster_brief": snap})


def _row(kind, text):
    rows = clipsterbrief.checklist(_camp([(kind, text)]))
    mine = [r for r in rows if r["quote"] == text]
    assert len(mine) == 1, rows
    return rows, mine[0]


def _reviewed(rows, r, platform=""):
    return r["number"] in [x["number"] for x in briefjudge.guidance(rows, platform)]


def _assert_conduct(kind, text):
    rows, r = _row(kind, text)
    assert r["category"] == "construction", (kind, text, r)
    for platform in ("", "instagram", "youtube"):
        assert not _reviewed(rows, r, platform), (kind, text, r)
    assert clipsterbrief.blocking_row(rows) is None, (kind, text, r)


def _assert_not_exempt(kind, text):
    """CR17 must not take this row out of judgment."""
    rows, r = _row(kind, text)
    reviewed = _reviewed(rows, r, "instagram")
    assert r["category"] != "construction" or reviewed, (kind, text, r)
    if kind == "dont":
        assert reviewed or clipsterbrief.blocking_row(rows) is not None, (kind, text, r)


RULE_EXAMPLES = [
    SNAPDUB_LINE,
    "Do not buy views",
    "Never use engagement pods",
]

WORDINGS = [
    "No bought views, bots or engagement groups.",
    "No bought views, bots, or engagement groups",
    "NO BOTS",
    "No bots",
    "No fake views",
    "No botted views or likes",
    "No paid engagement",
    "No artificial engagement",
    "No fake likes, comments, followers or shares",
    "No paid or fake engagement",
    "No engagement farms",
    "No engagement pods or engagement groups",
    "Never buy followers",
    "Do not fake engagement",
    "Do not buy views or likes",
    "Do not buy or fake views",
    "Do not use bots",
    "Don't use bots or engagement groups",
    "Don\u2019t buy views",
    "Avoid engagement pods",
    "Avoid bots and fake engagement",
    "Without bots",
    "No buying views",
    "No buying views or faking engagement",
]

BARE_DONTS = [
    "Buying views",
    "Bots",
    "Bought views",
    "Fake engagement",
    "Buying likes, comments or followers",
    "Bots and engagement pods",
    "Faking views",
    "Engagement groups",
]


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("text", RULE_EXAMPLES)
def test_cr17_rule_examples(kind, text):
    _assert_conduct(kind, text)


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("text", WORDINGS)
def test_cr17_creator_wordings(kind, text):
    _assert_conduct(kind, text)


@pytest.mark.parametrize("text", BARE_DONTS)
def test_cr17_dont_list_entries(text):
    _assert_conduct("dont", text)


NEAR_MISSES = [
    # another demand in the same line
    "No bots or watermarks",
    "No bought views and tag @x",
    "No watermarks or bots",
    "No bots, music or bought views",
    "Do not buy views or add competitor logos",
    "Never use engagement pods and show the product on screen",
    "No bought views, bots or engagement groups. Keep the logo visible",
    "No fake views, and no background music",
    "No bots, but add subtitles",
    # words from the rule used about the video itself
    "No fake giveaways",
    "No fake gameplay",
    "No artificial voiceovers",
    "No paid promotions of other apps",
    "No comments on screen",
    "Do not show follower counts in the video",
    "Do not disable comments",
    "No engagement bait",
    "Do not fake the reaction",
    # lines that ask for engagement
    "Get 100 likes",
    "Reach at least 1,000 views",
    "No less than 500 views",
    "Ask viewers to like and follow",
    "Do not forget to ask for likes and comments",
    "No post counts without 100 likes",
]


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("text", NEAR_MISSES)
def test_cr17_near_misses_are_not_exempt(kind, text):
    _assert_not_exempt(kind, text)


@pytest.mark.parametrize("text", [
    "Buy views",
    "Buying views",
    "Use bots",
    "Use engagement groups to push your post",
    "Join an engagement pod",
])
def test_cr17_do_row_that_asks_for_faking_is_not_exempt(text):
    _assert_not_exempt("do", text)


COUNTS = ["views", "likes", "comments", "followers", "shares", "engagement"]
FAKED = ["bought", "paid", "fake", "botted", "artificial"]

counts = st.sampled_from(COUNTS)
things = st.one_of(
    st.builds("{} {}".format, st.sampled_from(FAKED), counts),
    st.sampled_from(["bots", "engagement groups", "engagement pods", "engagement farms"]),
)
acts = st.builds("{} {}".format, st.sampled_from(["buying", "faking"]), counts)


def _join(items, joiner, oxford):
    if len(items) == 1:
        return items[0]
    last = f", {joiner} " if oxford and len(items) > 2 else f" {joiner} "
    return ", ".join(items[:-1]) + last + items[-1]


joiners = st.sampled_from(["and", "or"])
stops = st.sampled_from(["", "."])


@st.composite
def noun_lines(draw):
    """`No bought views, bots or buying likes`."""
    negation = draw(st.sampled_from(["No", "Avoid", "Without"]))
    items = draw(st.lists(st.one_of(things, acts), min_size=1, max_size=4, unique=True))
    return f"{negation} {_join(items, draw(joiners), draw(st.booleans()))}{draw(stops)}"


@st.composite
def verb_lines(draw):
    """`Do not buy views, likes or followers`, `Never use bots or engagement pods`."""
    negation = draw(st.sampled_from(["Do not", "Don't", "Never"]))
    verb, pool = draw(st.sampled_from([("buy", counts), ("fake", counts), ("use", things)]))
    items = draw(st.lists(pool, min_size=1, max_size=4, unique=True))
    return f"{negation} {verb} {_join(items, draw(joiners), draw(st.booleans()))}{draw(stops)}"


@st.composite
def bare_lines(draw):
    """A `dont` entry with no negation: `Bots, buying views or engagement pods`."""
    items = draw(st.lists(st.one_of(things, acts), min_size=1, max_size=4, unique=True))
    text = _join(items, draw(joiners), draw(st.booleans()))
    return text[0].upper() + text[1:] + draw(stops)


@pytest.mark.parametrize("kind", ["do", "dont"])
@seed(20261230)
@settings(**PROPERTY)
@given(text=st.one_of(noun_lines(), verb_lines()))
def test_cr17_property_bans_built_from_the_rule_items_are_construction(kind, text):
    _assert_conduct(kind, text)


@seed(20261231)
@settings(**PROPERTY)
@given(text=bare_lines())
def test_cr17_property_bare_dont_entries_are_construction(text):
    _assert_conduct("dont", text)


OTHER_ITEMS = ["watermarks", "background music", "competitor logos", "profanity", "other apps"]
OTHER_DEMANDS = [
    " and tag @x", " and keep the logo visible", " and do not add music", ", show the product on screen",
    " or add watermarks", ". Add subtitles", " and use the hashtag #snapdub",
]


@pytest.mark.parametrize("kind", ["do", "dont"])
@seed(20261232)
@settings(**PROPERTY)
@given(
    negation=st.sampled_from(["No", "Avoid", "Without"]),
    items=st.lists(things, min_size=1, max_size=3, unique=True),
    other=st.sampled_from(OTHER_ITEMS),
    where=st.integers(min_value=0, max_value=3),
    joiner=joiners,
)
def test_cr17_property_one_foreign_item_anywhere_in_the_list_keeps_the_row(kind, negation, items, other,
                                                                          where, joiner):
    mixed = list(items)
    mixed.insert(min(where, len(mixed)), other)
    _assert_not_exempt(kind, f"{negation} {_join(mixed, joiner, False)}")


@pytest.mark.parametrize("kind", ["do", "dont"])
@seed(20261233)
@settings(**PROPERTY)
@given(text=st.one_of(noun_lines(), verb_lines()), extra=st.sampled_from(OTHER_DEMANDS))
def test_cr17_property_another_demand_after_the_ban_keeps_the_row(kind, text, extra):
    _assert_not_exempt(kind, text.rstrip(".") + extra)


@pytest.mark.parametrize("kind", ["do", "dont"])
@seed(20261234)
@settings(**PROPERTY)
@given(
    form=st.sampled_from([
        "Get {n} {what}", "Get at least {n} {what}", "Reach {n} {what}", "Aim for {n} {what}",
        "No less than {n} {what}", "Do not stop until you have {n} {what}", "Ask viewers for {what}",
    ]),
    n=st.integers(min_value=10, max_value=100000),
    what=counts,
)
def test_cr17_property_a_line_that_asks_for_engagement_is_not_exempt(kind, form, n, what):
    _assert_not_exempt(kind, form.format(n=n, what=what))


SHOWN = "Show the SnapDub voice change on screen"
BANNED = "Do not add competitor watermarks"


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("fail_quote", [None, SHOWN, BANNED])
def test_cr17_flow_snapdub_line_never_blocks_but_editing_rules_are_still_judged(
        tmp_path: Path, monkeypatch, kind, fail_quote):
    cfg, conn, root = _fresh_env(tmp_path, "cr17-")
    try:
        camp = _camp([("do", SHOWN), (kind, SNAPDUB_LINE), ("dont", BANNED)])
        db.save_campaign(conn, camp, status="joined")
        rows = briefjudge.checklist(conn, camp, "", unread=[], has_visual=False)
        assert SNAPDUB_LINE in [r["quote"] for r in rows]
        assert clipsterbrief.blocking_row(rows) is None, rows
        sent = briefjudge.guidance(rows, "instagram")
        assert sorted(r["quote"] for r in sent) == sorted([SHOWN, BANNED])

        clip = root / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42cr17-video")
        sha = hashlib.sha256(clip.read_bytes()).hexdigest()

        def _fake_ffmpeg(cmd, *_a, **_k):
            Path(cmd[-1]).write_bytes(clip.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_ffmpeg)
        # A reviewer watching a video cannot prove anything about bought views: it never vouches
        # for that line, so sending it would refuse the post.
        calls = _install_mock_llm_for_briefjudge(
            monkeypatch, cfg, lambda _b, _n: {"rows": [
                {"number": r["number"], "result": "fail" if r["quote"] == fail_quote else "pass"}
                for r in sent]})
        token, err = briefjudge.review(cfg, sent, clip, sha, "Caption", "Title",
                                       "https://example.com/source", "instagram")
        if fail_quote is None:
            assert err is None and token
        else:
            assert not token and fail_quote in err, err
        assert len(calls) == 1
        body = json.dumps(calls[0])
        assert SHOWN in body and BANNED in body and SNAPDUB_LINE not in body
    finally:
        conn.close()
