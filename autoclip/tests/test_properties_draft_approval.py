"""Property tests D1, D2, D4, D5 for "hold campaigns that need draft approval" (ROUND-SPEC.md, mathematical form).

Written from ROUND-SPEC.md and the public surface only, never from the implementation. The seam is the one named in
tests/test_draft_approval.py: campaignstatus.DRAFT_REASON, classify(data_status, status_line, pre_approval=False),
read_public(campaign). All property tests use generated inputs with derandomize=True (D1 pure is an exhaustive check).

Notation. For a campaign c: acc(c) is "the latest reading says accepting", reason(c) its reason, pre(c) the flag
configuration.requirement.preApproval of c's own record being exactly true.

  D1  acc(c) <=> data_status = "active" and line accepting and not pre(c);  pre(c) => not acc(c);
      (pre(c) and data_status = "active" and line accepting) => reason(c) = "needs draft approval";
      for every other cell the reason is the one classify gives without the flag.
      Proved by enumeration over 2 x data status x status line (test_D1_classify_exhaustive_by_enumeration) and
      sampled over generated pages through read_public (test_D1_read_public_...).
  D2  reason(c) = "needs draft approval"  =>  for every account a and every clip x of c: x not in Elig(a) and
      status(x) = ready, and no clip of c is posted.
  D4  a draft form found for post p  =>  |submissions(p)| = 1, status = expired, no further page load for p
      (retries(p) = 0), the closing reason starts with "campaign paused: needs draft approval".
  D5  a record that has draftCaptionRequired (true or false) and preApproval false or missing, in any company of other
      records and visible words, is never held by this rule.

Each property also counts the situations it really exercised and fails when the generator never produced one.
"""
from __future__ import annotations

import itertools
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from hypothesis import HealthCheck, Phase, given, settings, strategies as st

from autoclip import loop
from conftest import iso  # noqa: F401
from test_campaign_paused import cs, need, warning_events, notices
from test_campaign_status_gaps_read import FakeClient, campaign, stand_in_decoder
from test_campaign_status_gaps_submit import closing_reasons
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    env,
    guards,
    make_post,
    run_submit,
    sub_rows,
)
from test_properties_campaign_paused import AGES, NOW, PLATFORMS, Ctx, as_utc, pworld
from test_draft_approval import (
    ABSENT,
    CID,
    DRAFT,
    OTHER_CID,
    DraftPages,
    DraftSite,
    detail_html,
    record,
)

SETTINGS = dict(max_examples=40, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much,
                                       HealthCheck.function_scoped_fixture])
SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module runs the real read_public (the autouse stub is off)
ACCEPTING_LINE = "Accepting clips"


def accepting_line(line) -> bool:
    return line is not None and line.strip().lower().startswith("accepting")


# ================================================================================================================
# D1: classify, a proof by enumeration
# ================================================================================================================
def test_D1_classify_exhaustive_by_enumeration():
    """For every (pre_approval, data status, status line) of the alphabets:

        accepting = (data_status == "active") and accepting(line) and not pre_approval
        pre_approval and data_status == "active" and accepting(line)  =>  reason == "needs draft approval"
        otherwise the reason is exactly the reason classify gives without the flag

    The alphabets hold every shape the rule distinguishes (missing, empty, matching prefix in each case and with
    padding, look-alikes, one line longer than 200 characters)."""
    need()
    data_alphabet = [None, "", "active", "paused", "completed", "closed", "draft", "pending", "inactive", "Active"]
    lines = [None, "", " ", "\t\n", "Accepting", "accepting", "ACCEPTING", "AcCePtInG submissions", "  Accepting submissions  ",
             "\tAccepting until Dec 30\n", "Accepting " + "x" * 400, "Not accepting submissions", "not accepting",
             "Currently accepting", "Re-accepting", "Paused by the brand since Dec 15", "Out of budget", "Refunded",
             "Closed", "Completed", "Pending review", "Accept", "Draft approval needed", "needs draft approval"]
    cells = reached = 0
    for pre, data_status, line in itertools.product((False, True), data_alphabet, lines):
        cells += 1
        got, reason = cs.classify(data_status, line, pre_approval=pre)
        base_ok, base_reason = cs.classify(data_status, line)
        would_accept = data_status == "active" and accepting_line(line)
        assert base_ok is would_accept, (data_status, line)
        assert got is (would_accept and not pre), (pre, data_status, line)
        if pre:
            assert got is False
        assert isinstance(reason, str) and 0 < len(reason.strip()) and len(reason) <= 200 or got, (pre, data_status, line)
        if pre and would_accept:
            assert reason == cs.DRAFT_REASON == DRAFT == "needs draft approval", (data_status, line, reason)
            reached += 1
        else:
            assert (got, reason) == (base_ok, base_reason), (pre, data_status, line)
    assert cells == 2 * len(data_alphabet) * len(lines)
    assert reached == 7, "the enumeration holds exactly the 7 accepting lines under data status active"


# ================================================================================================================
# generators of pages
# ================================================================================================================
OWN_PRE = ["absent", False, True, "true", "True", 1, 0, None, "yes", "false"]
OTHER_PRE = ["absent", False, True]
CAPTION = ["absent", True, False]
WHERE = ["requirement", "requirement", "requirement", "top", "config", "rules"]
LINES = [ACCEPTING_LINE, ACCEPTING_LINE, "Not accepting new clips", "Paused by the brand since Dec 15", None]
DATA = ["active", "active", "active", "paused", "completed"]
WORDS = [(), ("Submit a draft caption for review",), ("Draft approval",), ("needs draft approval", "Drafts welcome")]


def own_flag_true(pre, where) -> bool:
    return pre is True and where == "requirement"


@st.composite
def pages(draw, *, pre=OWN_PRE, where=WHERE):
    return dict(
        pre=draw(st.sampled_from(pre)), caption=draw(st.sampled_from(CAPTION)), where=draw(st.sampled_from(where)),
        other_pre=draw(st.sampled_from(OTHER_PRE)), other_caption=draw(st.sampled_from(CAPTION)),
        other_first=draw(st.booleans()), flags_first=draw(st.booleans()), copy=draw(st.sampled_from(["both", "raw"])),
        data=draw(st.sampled_from(DATA)), line=draw(st.sampled_from(LINES)), words=draw(st.sampled_from(WORDS)),
        with_other=draw(st.booleans()))


def build_page(spec: dict) -> str:
    own = record(CID, pre=spec["pre"], caption=spec["caption"], where=spec["where"], flags_first=spec["flags_first"])
    flight = (own,)
    if spec["with_other"]:
        other = record(OTHER_CID, pre=spec["other_pre"], caption=spec["other_caption"])
        flight = (other, own) if spec["other_first"] else (own, other)
    decoded = dict(own) if spec["copy"] == "both" else {"id": CID, "title": own["title"], "kind": "clipping"}
    return detail_html(CID, data_status=spec["data"], status_line=spec["line"], decoded=decoded, flight=flight,
                       visible=spec["words"])


def read(html: str):
    from autoclip.scout import contentrewards as cr

    client = FakeClient(html)
    with patch.object(cr, "parse_detail", stand_in_decoder):
        with cs.use_client(client):
            return cs.read_public(campaign(CID))


# ================================================================================================================
# D1 through read_public
# ================================================================================================================
STATS1 = {"held_by_draft": 0, "accepting": 0, "other_reason": 0, "unknown_line": 0}


@settings(**{**SETTINGS, "max_examples": 120})
@given(spec=pages())
def _d1_read(spec) -> None:
    if spec["line"] is None:
        with pytest.raises(ValueError):  # LI2: missing visible status line is unknown intake
            read(build_page(spec))
        STATS1["unknown_line"] += 1
        return
    reading = read(build_page(spec))
    pre = own_flag_true(spec["pre"], spec["where"])
    would = spec["data"] == "active" and accepting_line(spec["line"])
    assert reading.accepting is (would and not pre), spec
    if pre:
        assert reading.accepting is False
    if pre and would:
        assert reading.reason == cs.DRAFT_REASON == DRAFT, spec
        STATS1["held_by_draft"] += 1
    else:
        assert reading.reason == cs.classify(spec["data"], spec["line"])[1], spec
        STATS1["accepting" if reading.accepting else "other_reason"] += 1


def test_D1_read_public_follows_the_flag_of_the_campaigns_own_record_only():
    need()
    _d1_read()
    assert STATS1["held_by_draft"] > 0, "the generator never produced a held page: the property was vacuous"
    assert STATS1["accepting"] > 0 and STATS1["other_reason"] > 0 and STATS1["unknown_line"] > 0


# ================================================================================================================
# D5 never by word
# ================================================================================================================
STATS5 = {"pages": 0, "with_caption": 0, "other_true": 0, "words": 0}


@settings(**SETTINGS)
@given(spec=pages(pre=["absent", False, "true", 1, None, "yes"]))
def _d5(spec) -> None:
    spec = dict(spec, data="active", line=ACCEPTING_LINE)
    reading = read(build_page(spec))
    assert reading.accepting is True, f"held by a rule that is not about this campaign's preApproval: {spec}"
    assert reading.reason != DRAFT
    STATS5["pages"] += 1
    STATS5["with_caption"] += spec["caption"] is not ABSENT
    STATS5["other_true"] += bool(spec["with_other"] and spec["other_pre"] is True)
    STATS5["words"] += bool(spec["words"])


def test_D5_draft_caption_required_other_records_and_the_word_draft_never_hold_a_campaign():
    need()
    _d5()
    assert STATS5["pages"] > 0
    assert STATS5["with_caption"] > 0, "the generator never put draftCaptionRequired on a page"
    assert STATS5["other_true"] > 0, "the generator never put a true flag into another campaign's record"
    assert STATS5["words"] > 0, "the generator never put the word draft into the visible text"


# ================================================================================================================
# D2 Hold
# ================================================================================================================
STATS2 = {"held": 0, "held_by_page": 0, "held_stored": 0, "posts": 0}


@st.composite
def d2_specs(draw):
    """Up to 4 campaigns of random state, and in about half the examples a first campaign that is deliberately the
    top scorer (95, above every other score) whose own page carries the draft flag while its stored reading is
    missing or older than the 60 minute freshness window: the only way to hold it is to read the flagged page."""
    rest = draw(st.lists(
        st.tuples(st.sampled_from([10.0, 30.0, 50.0, 70.0, 90.0]),
                  st.sampled_from(["none", "acc", "draft", "draft", "paused"]),
                  st.sampled_from(AGES),
                  st.sampled_from(["acc", "draft", "paused", "down"]),
                  st.integers(1, 2)),
        min_size=1, max_size=3))
    if draw(st.booleans()):
        state = draw(st.sampled_from(["none", "acc"]))
        age = draw(st.sampled_from([61, 90, 180, 720]))
        rest = [(95.0, state, age, "draft", 1)] + rest
    return rest


@settings(**SETTINGS)
@given(specs=d2_specs())
def _d2(specs) -> None:
    with pworld() as ctx:
        ctx.page.__class__ = DraftPages     # the page of one example may carry the flag: (data, line, pre_approval)
        for i, (score, state, age, page, n_clips) in enumerate(specs):
            cid = f"cr-d{i}"
            ctx.campaign(cid, score)
            for j in range(n_clips):
                ctx.clip(cid, 60.0 + 10 * j + i)
            if state == "acc":
                ctx.put(cid, True, age)
            elif state == "draft":
                cs.record(ctx.conn, cid, cs.Reading(accepting=False, reason=DRAFT, ts=NOW - timedelta(minutes=age)))
            elif state == "paused":
                ctx.put(cid, False, age)
            if page == "acc":
                ctx.page.accepting(cid)
            elif page == "draft":
                ctx.page.draft(cid)
            elif page == "paused":
                ctx.page.paused(cid)
            else:
                ctx.page.down(cid)
        ctx.stage("ig1")                    # a real pass: stale or unread campaigns are read now
        held = {}
        for i in range(len(specs)):
            cid = f"cr-d{i}"
            reading = cs.latest(ctx.conn, cid)
            if reading is not None and reading.reason == DRAFT:
                assert reading.accepting is False
                held[cid] = specs[i]
        for i, (score, state, age, page, n_clips) in enumerate(specs):
            if state == "draft":
                assert f"cr-d{i}" in held, "a stored draft reading is never replaced by the post stage"
        held_clips = {c for cid in held for c in ctx.clips[cid]}
        STATS2["held"] += len(held)
        STATS2["held_stored"] += sum(1 for s in held.values() if s[1] == "draft")
        STATS2["held_by_page"] += sum(1 for s in held.values() if s[1] != "draft")
        for account in ("ig1", "ig2"):
            assert ctx.eligible(account).isdisjoint(held_clips), f"{account} is offered a clip of a campaign that needs draft approval"
            planned = ctx.stage(account, dry=True)
            assert str(planned.get("clip", "")) not in held_clips, planned
        for clip_id, cid in ctx.posted():
            assert cid not in held, f"{cid} was posted although it needs draft approval"
            STATS2["posts"] += 1
        for cid in held:
            for clip_id in ctx.clips[cid]:
                assert ctx.clip_status(clip_id) == "ready"
            assert ctx.rows("SELECT status FROM campaigns WHERE id=?", (cid,)) == [("joined",)]
        # one warning event per campaign that went into the draft hold from accepting or no reading, none repeated
        events = [e for e in warning_events(ctx) if e.get("reason") == DRAFT]
        assert len(events) == len({e.get("campaign_id") for e in events}), "a draft hold was announced twice"


def test_D2_a_campaign_that_needs_draft_approval_offers_no_clip_and_keeps_them_ready():
    need()
    _d2()
    assert STATS2["held_stored"] > 0, "the generator never held a clip from a stored draft reading"
    assert STATS2["held_by_page"] > 0, "the generator never held a clip from a page that carries the flag"
    assert STATS2["posts"] > 0, "the generator never posted anything"


# ================================================================================================================
# D4 Submit
# ================================================================================================================
STATS4 = {"cases": 0, "loads": 0}


@settings(**dict(SETTINGS, max_examples=6, phases=[Phase.generate]))  # no shrinking: every example opens Chrome
@given(variant=st.sampled_from(["modal", "button", "inline"]),
       heading=st.sampled_from(["Submit a draft to Matchday FC for review", "SUBMIT A DRAFT TO MATCHDAY FC FOR REVIEW",
                                "submit a draft to Another Brand Clips for review"]),
       extra=st.integers(1, 3), step=st.sampled_from([1, 2, 5]))
def _d4(env, run_submit, make_post, monkeypatch, variant, heading, extra, step) -> None:
    from realbrowser import patched_browser

    site = DraftSite(variant=variant, heading=heading)
    pid = make_post()
    # PS9 claims submissions by canonical video key (platform, shortcode), so each example needs its own video.
    code = f"D4FORM{pid:04d}xyz"
    env.conn.execute(
        "UPDATE posts SET post_url=?, post_id=? WHERE id=?",
        (f"https://www.instagram.com/reel/{code}/", code, pid),
    )
    env.conn.commit()
    result, calls = run_submit(site, pid)
    rows = sub_rows(env, pid)
    assert [str(r[0]).lower() for r in rows] == ["expired"], (variant, heading, rows)
    assert str(rows[0][1] or "").startswith("campaign paused: needs draft approval"), rows
    assert str(result.status).lower() == "expired"
    assert any(r.startswith("campaign paused: needs draft approval") for r in closing_reasons(env)), closing_reasons(env)
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and reading.accepting is False and reading.reason == DRAFT
    assert site.all("press") == [] and site.all("file_chosen") == [] and site.posts == []
    loads = len(site.all("load"))
    assert loads >= 1, f"each example must open the draft form page ({variant}, {heading})"
    base = datetime.now(timezone.utc)
    with patched_browser(monkeypatch, site):
        for k in range(1, extra + 1):
            loop.submit_stage(env.conn, env.cfg, now=base + timedelta(minutes=k * step), post_id=pid)
    assert len(site.all("load")) == loads, f"the page was loaded again for the same post ({variant}, {heading})"
    assert sub_rows(env, pid) == rows
    STATS4["cases"] += 1
    STATS4["loads"] += loads


def test_D4_a_draft_form_closes_the_post_in_one_try_and_is_never_retried(env, run_submit, make_post, monkeypatch):
    need()
    _d4(env=env, run_submit=run_submit, make_post=make_post, monkeypatch=monkeypatch)
    assert STATS4["cases"] > 0
    assert STATS4["loads"] > 0, "the page was never opened: the property did not exercise the form"
