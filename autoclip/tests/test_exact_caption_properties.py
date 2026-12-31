"""One generated-input test per rule EC1 to EC4 (EC5's is in test_exact_caption_unchanged.py, beside its recording).

Fixed seed, no example database. The expected value of every example follows from how the input was built.
"""
from __future__ import annotations

import itertools
import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from exactkit import (ACCOUNT_OF, D, HOOKS, MENTION, PLATFORMS, change_campaign, disclosures_in, ec, has_tag, logged,
                      make_world, paid, post_until_tried, rows_of)

SEED = 20261223
SETTINGS = dict(deadline=None, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow,
                                       HealthCheck.data_too_large, HealthCheck.filter_too_much])


@pytest.fixture
def new_world(make_env, monkeypatch):
    """A fresh world per generated example."""
    root = tempfile.TemporaryDirectory(prefix="exact-")
    opened: list = []
    seq = itertools.count()

    def make():
        for old in opened:
            old.conn.close()
        opened.clear()
        n = next(seq)
        d = Path(root.name) / str(n)
        d.mkdir()
        w = make_world(make_env, monkeypatch, d, name=f"h{n}")
        opened.append(w)
        return w

    yield make
    for old in opened:
        old.conn.close()
    root.cleanup()


WORD = st.sampled_from("you push the fight loot exfil squad door enemy waits gear stays behind crème 50% it's 🔪 MW4".split())
SENTENCE = st.builds(lambda words, end: "Run " + " ".join(words) + " now" + end,
                     st.lists(WORD, min_size=1, max_size=10), st.sampled_from([".", "?", "!"]))
ORDINARY_TAGS = ["#DMZ", "#MW4DMZ", "#ExtractionShooter", "#gaming", "#Adventure", "#clutch"]


@st.composite
def good_captions(draw, *, max_ordinary: int = 4):
    """A caption that meets every requirement and holds nothing any clean-up has reason to touch."""
    lines = [draw(SENTENCE) + " " + MENTION]
    for _ in range(draw(st.integers(0, 3))):
        lines += [""] * draw(st.integers(0, 2)) + [draw(SENTENCE)]
    tag = draw(st.sampled_from(["#Ad", "#ad", "#Advertisement", "#Sponsored"]))
    tags = draw(st.lists(st.sampled_from(ORDINARY_TAGS), max_size=max_ordinary))
    lines += ["", tag, " ".join(tags)] if tags else ["", tag]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------------------- EC1
@seed(SEED)
@settings(max_examples=40, **SETTINGS)
@given(text=good_captions(max_ordinary=5), title=SENTENCE.map(lambda s: s[:69].rstrip()), platform=st.sampled_from(PLATFORMS),
       eol=st.sampled_from(["\n", "\r\n"]), pad=st.sampled_from(["", "\n", "  \n\n", "\t"]),
       accident=st.sampled_from([None, None, "fail", "unknown_live"]))
def test_ec1_word_for_word(new_world, text, title, platform, eol, pad, accident):
    if platform == "instagram":
        lines = text.split("\n")
        if lines and lines[-1].startswith("#") and len(lines[-1].split()) > 4:
            lines[-1] = " ".join(lines[-1].split()[:4])
            text = "\n".join(lines)
    w = new_world()
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, pad + text.replace("\n", eol) + pad, title)
    w.restart()
    if accident:
        w.site.script = {ACCOUNT_OF[platform]: [accident]}
    post_until_tried(w, cid)
    w.run(5 if accident else 0, stages=("recheck", "post"))
    tries = w.tries(cid)
    assert tries, f"never posted: {logged(w)[-1500:]}"
    for t in tries:
        assert t["text"] == text
        if platform == "youtube":
            assert t["title"] == title
    for look in w.site.looked_for:
        assert look["wanted"] == (title if platform == "youtube" else text)


# ---------------------------------------------------------------------------------------------------------------- EC2
REQUIRED = ["#Ad", "#Advertisement", "#Sponsored", "#MW4DMZ"]
FAULTS = ("none", "none", "no mention", "longer mention", "no outside tag", "longer outside tag", "no disclosure",
          "lookalike disclosure", "unlisted disclosure", "banned tag", "empty caption", "empty title", "long caption", "long title")


@pytest.fixture
def door(make_env, monkeypatch, tmp_path):
    w = make_world(make_env, monkeypatch, tmp_path)
    return w, paid(w, tags=REQUIRED)


@seed(SEED)
@settings(max_examples=150, **SETTINGS)
@given(fault=st.sampled_from(FAULTS), body=SENTENCE, disclosure=st.just(""),
       casing=st.sampled_from([str.lower, str.upper, str.title]), banned=st.sampled_from(["#fyp", "#Reels", "#VIRAL", "#explore"]),
       over=st.integers(1, 40), listed=st.lists(st.sampled_from(D), min_size=1, max_size=3, unique=True), pick=st.integers(0, 2))
def test_ec2_refused_at_the_door(door, fault, body, disclosure, casing, banned, over, listed, pick):
    w, cid = door
    module = ec()
    # R1: the disclosure must be one this campaign lists. `disclosure` is one it does not list, only for that fault.
    if fault == "unlisted disclosure" and len(listed) < 3:
        disclosure = [t for t in D if t not in listed][pick % (3 - len(listed))]
    else:
        disclosure = listed[pick % len(listed)]
        fault = "none" if fault == "unlisted disclosure" else fault
    change_campaign(w, cid, required_tags=[*listed, "#MW4DMZ"])
    mention, outside, tag, title = casing(MENTION), casing("#mw4dmz"), casing(disclosure), "A fair title."
    if fault == "no mention":
        mention = ""
    elif fault == "longer mention":
        mention += "2"
    elif fault == "no outside tag":
        outside = ""
    elif fault == "longer outside tag":
        outside += "x"
    elif fault == "no disclosure":
        tag = ""
    elif fault == "lookalike disclosure":
        tag += "venture"
    caption = f"{body} {mention}\n\n{tag}\n{outside}"
    if fault == "banned tag":
        caption += f" {banned}"
    elif fault == "empty caption":
        caption = " \n " * (over % 3)
    elif fault == "empty title":
        title = " " * (over % 3)
    elif fault == "long caption":
        caption += " z" + "a" * (2200 + over - len(caption) - 2)
        assert len(caption) == 2200 + over
    elif fault == "long title":
        title = "t" * (69 + over)

    module.clear(w.conn, cid)
    before = rows_of(w.conn)
    if fault == "none":
        module.set(w.conn, cid, caption, title)
        assert tuple(module.get(w.conn, cid)) == (caption.strip(), title)
    else:
        with pytest.raises(ValueError) as e:
            module.set(w.conn, cid, caption, title)
        assert str(e.value).strip()
        assert rows_of(w.conn) == before
        assert module.get(w.conn, cid) is None


# ---------------------------------------------------------------------------------------------------------------- EC3
@seed(SEED)
@settings(max_examples=30, **SETTINGS)
@given(text=good_captions(), platform=st.sampled_from(PLATFORMS),
       change=st.sampled_from(["nothing", "new tag", "new mention"]), word=st.sampled_from(["zulu", "kestrel", "onyx"]),
       failed_first=st.booleans())
def test_ec3_checked_again(new_world, text, platform, change, word, failed_first):
    w = new_world()
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, text, "A fair title.")
    if failed_first:
        w.site.script = {ACCOUNT_OF[platform]: ["fail"]}
        post_until_tried(w, cid)
        assert [t["text"] for t in w.tries(cid)] == [text]
    before = len(w.tries(cid))
    if change == "new tag":
        change_campaign(w, cid, required_tags=["#Ad", "#Advertisement", "#Sponsored", f"#{word}"])
    elif change == "new mention":
        change_campaign(w, cid, required_mentions=[MENTION, f"@{word}"])
    w.run(30, stages=("recheck", "post"))
    later = w.tries(cid)[before:]
    if change == "nothing":
        assert [t["text"] for t in later] == [text]
    else:
        assert later == []
        assert word in logged(w)


# ---------------------------------------------------------------------------------------------------------------- EC4
SPELLINGS = ["#Ad", "#ad", "#AD", "#Advertisement", "#advertisement", "#Sponsored", "#SPONSORED"]
OTHERS = ["#mw4", "#dmz", "#Adventure", "#Ads", "#squad"]


@seed(SEED)
@settings(max_examples=40, **SETTINGS)
@given(disclosures=st.lists(st.sampled_from(SPELLINGS), min_size=1, max_size=3, unique_by=str.lower),
       others=st.lists(st.sampled_from(OTHERS), max_size=3, unique=True), shuffle=st.randoms(use_true_random=False),
       own=st.lists(st.sampled_from(["#sponsored", "#ad", "#advertisement", "#fps", "#clutch"]), max_size=4, unique=True),
       platform=st.sampled_from(PLATFORMS), hook=st.sampled_from(HOOKS),
       said=st.sampled_from(["", "", "#Sponsored", "#ad", "#Advertisement"]))
def test_ec4_one_disclosure(new_world, disclosures, others, shuffle, own, platform, hook, said):
    required = disclosures + others
    shuffle.shuffle(required)
    listed = [t.lower() for t in required if t.lower() in D]
    want = "#ad" if "#ad" in listed else listed[0]
    w = new_world()
    cid = paid(w, platform=platform, tags=required, hook=hook)
    # R2: another disclosure tag among the clip's own tags or in its hook is dropped, also when one is required
    if said:
        hook = f"{hook} {said}"
    payload = json.loads(w.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload["hashtags"] = own
    w.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
    w.conn.commit()
    tries = post_until_tried(w, cid)
    assert tries, f"never posted: {logged(w)[-1500:]}"
    text = tries[0]["text"]
    assert [t.lower() for t in disclosures_in(text)] == [want], text
    assert all(has_tag(text, t) for t in others), text
