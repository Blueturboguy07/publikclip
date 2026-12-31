"""Hold campaigns that need draft approval before posting (ROUND-SPEC.md D1 to D6).

Written from ROUND-SPEC.md and the public surface only. Nothing here reads a function body under autoclip/src.

The live fault (2026-12-16): post 41 of Matchday FC went out and could not be submitted, because the campaign wants a
draft approved by the brand BEFORE posting. Its submit form is "Submit a draft to <campaign> for review" with a file
upload and no link field. The bot retried about once a minute for 30 minutes ("link input not found") and the
submission expired. The public campaign page carries, in the campaign's own record of the embedded page data,
"configuration": {"requirement": {"preApproval": true}}, with the quotes backslash-escaped in the raw HTML. A different
key, "draftCaptionRequired", means something else: no rule here may match on the word "draft".

THE PUBLIC CONTRACT these tests are written against (ROUND-SPEC.md, "Public contract")

    campaignstatus.DRAFT_REASON = "needs draft approval"
    campaignstatus.classify(data_status, status_line, pre_approval=False) -> (accepting, reason)
    campaignstatus.read_public(campaign) -> Reading     (reads the flag from the campaign's own record)

Page encoding. The payload decoder of the scout adapter is replaced by a stand-in that reads one JSON script element
(the same device as tests/test_campaign_status_gaps_read.py). The flag itself is also placed where the live page has it:
as a record inside a flight-data script string, with every quote escaped by a backslash. Pages here carry the flag in
the decoded payload and in the raw escaped record, both saying the same thing, except in the tests that name the raw
page only (D1 escaped-quote page) or put the flag in another campaign's record.

Sections
    D1  classify (pure) and read_public (real function, fake client, fake pages)
    D2  the hold, through the post stage, the plan and the scout (the fake read_public of test_campaign_paused)
    D3  one owner notice and one warning event per transition, with the reason
    D4  the submit form: real Chrome (headless) on a fake contentrewards.com page, as test_campaign_status_gaps_submit
    D5  never by word
    D6  other sources unchanged

Not covered here because the public contract does not say: how the bot reads the flag when the page has whitespace
inside the JSON (`"preApproval": true`), a flag spelled in plain unescaped quotes in the raw page, and the exact
status text of a submit button on the live draft page.
"""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest

from loopkit import _patch_everywhere  # noqa: F401  (also opts into the fixed midday clock of the loop suites)
from selfimprovekit import needs_you_text

# the world of the loop-level tests (post stage, plan, scout)
from test_campaign_paused import (
    ACCEPTING_LINE,
    NOW,
    OTHER,
    OTHER_TITLE,
    SAVVY,
    SAVVY_TITLE,
    PostSpy,
    PublicPages,
    World,
    cs,
    failure_counters,
    listed_copy,
    notices,
    run_scout,
    warning_events,
    world_text,
)
from test_campaign_status_gaps_read import FakeClient, campaign, stand_in_decoder

# the real browser harness of the submit tests
from test_campaign_status_gaps_submit import closing_reasons
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    CAMPAIGN_ID,
    CAMPAIGN_URL,
    POST_URL,
    Site,
    env,
    guards,
    make_post,
    run_submit,
    statuses,
    sub_rows,
)

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module calls the real read_public or scripts it itself
DRAFT = "needs draft approval"
CID = "4a7dff1e-3b2c-4d5e-9f10-a1b2c3d4e5f6"  # the Matchday FC style id
OTHER_CID = "9c0e11aa-7f6b-4a2d-8e33-5d6f7a8b9c10"
ABSENT = "absent"  # the key is not in the record


def need() -> None:
    if cs is None:
        pytest.fail("campaignstatus missing", pytrace=False)


@pytest.fixture(autouse=True)
def _seam(request):
    need()
    names = getattr(request, "fixturenames", ())
    if "no_decoder" not in names and "run_submit" not in names and "dw" not in names and "dlive" not in names:
        request.getfixturevalue("decoder")


@pytest.fixture
def decoder(monkeypatch):
    from autoclip.scout import contentrewards as cr

    monkeypatch.setattr(cr, "parse_detail", stand_in_decoder)


@pytest.fixture
def no_decoder():
    return None


# ================================================================================================================
# pages: the public detail page with the flag where the live page has it
# ================================================================================================================
def record(cid: str, *, pre=ABSENT, caption=ABSENT, where: str = "requirement", flags_first: bool = True,
           status: str = "active") -> dict:
    """One campaign record as the embedded page data holds it.

    where: "requirement" (configuration.requirement, the live place), "top" (flags at the top of the record),
    "config" (configuration.<flag>, one level too high), "rules" (configuration.rules.<flag>, another object)."""
    flags: dict = {}
    if pre is not ABSENT:
        flags["preApproval"] = pre
    if caption is not ABSENT:
        flags["draftCaptionRequired"] = caption
    rec: dict = {"id": cid, "title": "Matchday FC Clips", "kind": "clipping", "status": status,
                 "payout": {"cpm": 3.0, "minViews": 0}}
    if where == "top":
        rec.update(flags)
        rec["configuration"] = {"requirement": {"minDuration": 15, "maxDuration": 90}}
        return rec
    requirement = {"minDuration": 15, "maxDuration": 90}
    requirement = {**flags, **requirement} if flags_first else {**requirement, **flags}
    if where == "requirement":
        rec["configuration"] = {"requirement": requirement}
    elif where == "config":
        rec["configuration"] = {**flags, "requirement": {"minDuration": 15, "maxDuration": 90}}
    elif where == "rules":
        rec["configuration"] = {"requirement": {"minDuration": 15, "maxDuration": 90}, "rules": dict(flags)}
    else:  # pragma: no cover
        raise ValueError(where)
    return rec


def escaped(obj) -> str:
    """The JSON of `obj` as it sits inside a JavaScript string literal: every quote is backslash-escaped."""
    return json.dumps(json.dumps(obj, separators=(",", ":")))[1:-1]


def detail_html(cid: str, *, data_status="active", status_line: str | None = "Accepting clips", decoded: dict | None = None,
                flight: tuple[dict, ...] = (), visible: tuple[str, ...] = ()) -> str:
    """The public detail page: visible text, a visible "Status:" paragraph, the decoded payload (the stand-in decoder
    reads it) and the flight data in which each record in `flight` appears in escaped form."""
    body = "".join(f"<p>{x}</p>" for x in visible)
    if status_line is not None:
        body += f"<p>Status: {status_line}</p>"
    camp = dict(decoded) if decoded is not None else {"id": cid, "title": "Matchday FC Clips", "kind": "clipping"}
    camp["status"] = data_status
    payload = f'<script id="__detail" type="application/json">{json.dumps(camp)}</script>'
    chunks = "".join(f'self.__next_f.push([1,"{escaped({"queryKey": ["campaign", r["id"]], "state": {"data": r}})}"]);' for r in flight)
    flightdata = f"<script>{chunks}</script>" if chunks else ""
    return (f"<html><head><title>Campaign</title></head><body><h1>Matchday FC Clips</h1>{body}{payload}{flightdata}"
            f"</body></html>")


def page_for(cid: str, rec: dict, *, copy: str = "both", **kw) -> str:
    """A page about campaign `cid` whose own record is `rec`. copy: "both" (decoded payload and raw escaped record say
    the same) or "raw" (the decoded payload has no configuration at all: only the raw escaped record has the flag)."""
    decoded = dict(rec) if copy == "both" else {"id": cid, "title": rec["title"], "kind": "clipping"}
    return detail_html(cid, decoded=decoded, flight=(rec,), **kw)


def read(html: str, cid: str = CID):
    client = FakeClient(html)
    with cs.use_client(client):
        return cs.read_public(campaign(cid))


# ================================================================================================================
# D1: classify (pure)
# ================================================================================================================
def test_D1_the_reason_constant():
    assert cs.DRAFT_REASON == "needs draft approval"


def test_D1_pre_approval_on_an_otherwise_accepting_campaign_is_not_accepting_with_the_exact_reason():
    ok, reason = cs.classify("active", "Accepting submissions", pre_approval=True)
    assert ok is False
    assert reason == "needs draft approval"
    assert reason == cs.DRAFT_REASON


def test_D1_without_the_flag_nothing_changes_and_the_default_is_false():
    for line in ("Accepting submissions", "  accepting until Dec 30 "):
        assert cs.classify("active", line)[0] is True
        assert cs.classify("active", line, pre_approval=False) == cs.classify("active", line)
        assert cs.classify("active", line)[1] != DRAFT


@pytest.mark.parametrize("data_status, line", [
    ("paused", "Accepting submissions"),
    ("paused", "Paused by the brand since Dec 15"),
    ("completed", "Accepting submissions"),
    ("active", "Not accepting submissions"),
    ("active", "Closed"),
    ("active", None),
    ("active", ""),
    (None, "Accepting submissions"),
    (None, None),
])
def test_D1_a_campaign_that_is_not_accepting_for_another_reason_keeps_that_reason(data_status, line):
    plain = cs.classify(data_status, line)
    assert plain[0] is False
    flagged = cs.classify(data_status, line, pre_approval=True)
    assert flagged == plain, "the other reason is kept, the draft reason does not replace it"
    assert flagged[1] != cs.DRAFT_REASON


def test_D1_the_flag_never_makes_a_campaign_accepting():
    for data_status in (None, "", "active", "paused", "completed"):
        for line in (None, "", "Accepting submissions", "Not accepting", "Paused"):
            assert cs.classify(data_status, line, pre_approval=True)[0] is False


# ================================================================================================================
# D1: read_public reads the flag from the campaign's own record
# ================================================================================================================
def test_D1_a_page_whose_record_has_pre_approval_true_is_read_as_not_accepting_with_the_draft_reason():
    reading = read(page_for(CID, record(CID, pre=True)))
    assert reading.accepting is False
    assert reading.reason == "needs draft approval"
    assert reading.ts.tzinfo is not None and reading.ts.utcoffset() == timedelta(0)


@pytest.mark.parametrize("flags_first", [True, False])
@pytest.mark.parametrize("copy", ["both", "raw"])
def test_D1_the_escaped_quote_raw_page_is_read_wherever_the_flag_sits_in_the_requirement(flags_first, copy):
    """The live page: the record is inside a JS string, every quote backslash-escaped. With copy="raw" the decoded
    payload has no configuration at all, so the flag can only come from the raw escaped text."""
    rec = record(CID, pre=True, flags_first=flags_first)
    html = page_for(CID, rec, copy=copy)
    assert '\\"preApproval\\":true' in html, "setup: the raw page has the escaped form"
    if copy == "raw":
        assert '"preApproval":true' not in html and '"preApproval": true' not in html
    reading = read(html)
    assert (reading.accepting, reading.reason) == (False, DRAFT)


def test_D1_the_same_page_with_pre_approval_false_is_accepting():
    reading = read(page_for(CID, record(CID, pre=False)))
    assert reading.accepting is True and reading.reason == "accepting"


def test_D1_a_record_without_the_key_is_accepting():
    reading = read(page_for(CID, record(CID)))
    assert reading.accepting is True


@pytest.mark.parametrize("value", ["true", "True", "TRUE", 1, 0, None, "yes", "false", [True], {"on": True}, 1.0],
                         ids=["str-true", "str-True", "str-TRUE", "one", "zero", "null", "yes", "str-false", "list", "dict", "float"])
@pytest.mark.parametrize("copy", ["both", "raw"])
def test_D1_any_value_other_than_exactly_true_is_false(value, copy):
    reading = read(page_for(CID, record(CID, pre=value), copy=copy))
    assert reading.accepting is True, f"preApproval={value!r} must not hold the campaign"
    assert reading.reason != DRAFT


@pytest.mark.parametrize("where", ["top", "config", "rules"])
def test_D1_the_flag_counts_only_at_configuration_requirement_pre_approval(where):
    reading = read(page_for(CID, record(CID, pre=True, where=where)))
    assert reading.accepting is True, f"a preApproval true at {where!r} is not configuration.requirement.preApproval"


def test_D1_the_flag_with_other_requirement_keys_around_it_and_a_second_flag_is_still_read():
    rec = record(CID, pre=True, caption=True, flags_first=False)
    assert read(page_for(CID, rec)).reason == DRAFT
    rec = record(CID, pre=True, caption=False, flags_first=True)
    assert read(page_for(CID, rec)).reason == DRAFT


def test_D1_a_paused_campaign_with_the_flag_keeps_the_paused_reason():
    reading = read(page_for(CID, record(CID, pre=True), data_status="paused", status_line="Accepting clips"))
    assert reading.accepting is False
    assert "paused" in reading.reason.lower() and reading.reason != DRAFT


def test_D1_a_not_accepting_status_line_with_the_flag_keeps_the_line_as_the_reason():
    reading = read(page_for(CID, record(CID, pre=True), status_line="Not accepting new clips"))
    assert reading.accepting is False
    assert "Not accepting new clips" in reading.reason and reading.reason != DRAFT


def test_D1_a_missing_status_line_with_the_flag_keeps_the_missing_line_reason():
    with pytest.raises(ValueError, match="no readable intake status"):  # LI2: missing status line is unknown intake
        read(page_for(CID, record(CID, pre=True), status_line=None))


def test_D1_an_unreadable_page_still_raises_with_the_flag_logic_in_place():
    client = FakeClient(OSError("connection reset by peer"))
    with cs.use_client(client):
        with pytest.raises(OSError):
            cs.read_public(campaign(CID))


# ---- the flag inside a different campaign's record on the same page
@pytest.mark.parametrize("own_first", [True, False])
def test_D1_the_flag_in_a_different_campaigns_record_does_not_hold_this_campaign(own_first):
    own = record(CID, pre=False)
    other = record(OTHER_CID, pre=True)
    flight = (own, other) if own_first else (other, own)
    html = detail_html(CID, decoded=own, flight=flight)
    assert html.count('\\"preApproval\\":true') == 1, "setup: the only true flag is in the other campaign's record"
    reading = read(html)
    assert reading.accepting is True and reading.reason != DRAFT


@pytest.mark.parametrize("own_first", [True, False])
def test_D1_the_flag_in_a_different_campaigns_record_when_this_record_has_no_flag_key(own_first):
    own = record(CID)
    other = record(OTHER_CID, pre=True)
    flight = (own, other) if own_first else (other, own)
    reading = read(detail_html(CID, decoded=own, flight=flight))
    assert reading.accepting is True


@pytest.mark.parametrize("own_first", [True, False])
def test_D1_the_flag_in_this_campaigns_record_holds_it_even_if_another_record_says_false(own_first):
    own = record(CID, pre=True)
    other = record(OTHER_CID, pre=False)
    flight = (own, other) if own_first else (other, own)
    reading = read(detail_html(CID, decoded=record(CID), flight=flight))   # the flag is in the raw record only
    assert (reading.accepting, reading.reason) == (False, DRAFT)


def test_D1_two_records_with_ids_that_share_a_prefix_are_told_apart_exactly():
    own = record("cr-1", pre=False)
    near = record("cr-10", pre=True)
    reading = read(detail_html("cr-1", decoded=own, flight=(near, own)), cid="cr-1")
    assert reading.accepting is True, "the record of cr-10 is not the record of cr-1"
    own = record("cr-1", pre=True)
    near = record("cr-10", pre=False)
    reading = read(detail_html("cr-1", decoded=record("cr-1"), flight=(near, own)), cid="cr-1")
    assert reading.reason == DRAFT


def test_D1_the_reading_of_each_campaign_comes_from_its_own_page():
    pages = {
        "https://contentrewards.com/c/campaigns/" + CID: page_for(CID, record(CID, pre=True)),
        "https://contentrewards.com/c/campaigns/" + OTHER_CID: page_for(OTHER_CID, record(OTHER_CID, pre=False)),
    }
    client = FakeClient(pages=pages)
    with cs.use_client(client):
        a, b = cs.read_public(campaign(CID)), cs.read_public(campaign(OTHER_CID))
    assert (a.accepting, a.reason) == (False, DRAFT)
    assert b.accepting is True


# ================================================================================================================
# D5: never by word
# ================================================================================================================
@pytest.mark.parametrize("caption", [True, False])
@pytest.mark.parametrize("pre", [ABSENT, False])
@pytest.mark.parametrize("copy", ["both", "raw"])
def test_D5_a_page_with_draft_caption_required_and_no_pre_approval_is_accepting(caption, pre, copy):
    rec = record(CID, pre=pre, caption=caption)
    reading = read(page_for(CID, rec, copy=copy))
    assert reading.accepting is True and reading.reason != DRAFT


def test_D5_draft_caption_required_in_a_different_record_and_none_in_this_one():
    own = record(CID)
    other = record(OTHER_CID, caption=True)
    assert read(detail_html(CID, decoded=own, flight=(other, own))).accepting is True


def test_D5_draft_words_in_the_visible_text_do_not_hold_a_campaign():
    visible = ("Submit a draft caption for review", "Drafts are welcome", "Draft approval is not needed for this campaign",
               "Pre-approval of captions is optional", "needs draft approval")
    reading = read(page_for(CID, record(CID, caption=True), visible=visible))
    assert reading.accepting is True and reading.reason == "accepting"


def test_D5_the_flag_name_in_a_string_value_is_not_a_flag():
    rec = record(CID, pre=False)
    rec["description"] = 'Set "preApproval": true to require approval first'
    reading = read(page_for(CID, rec))
    assert reading.accepting is True


# ================================================================================================================
# the loop-level world (post stage, plan, scout): the fake read_public of test_campaign_paused, with the flag
# ================================================================================================================
class DraftPages(PublicPages):
    """PublicPages whose scripted page may also carry the flag: a page is (data status, status line) or
    (data status, status line, pre_approval). Every page goes through the real classify."""

    def draft(self, cid: str, line: str = ACCEPTING_LINE, data_status: str = "active") -> None:
        self.pages[cid] = (data_status, line, True)

    def __call__(self, campaign):
        cid = getattr(campaign, "id", campaign)
        self.calls.append(str(cid))
        page = self.pages.get(cid, ("active", ACCEPTING_LINE))
        if isinstance(page, BaseException):
            raise page
        data_status, line, *rest = page
        if rest and rest[0]:
            accepting, reason = cs.classify(data_status, line, pre_approval=True)
        else:  # an unflagged page goes through classify exactly as before the flag existed
            accepting, reason = cs.classify(data_status, line)
        return cs.Reading(accepting=accepting, reason=reason, ts=self.now)


@pytest.fixture
def paused_env(make_env, monkeypatch, public):
    from conftest import iso

    public.result = False
    created = iso(NOW - timedelta(days=12))
    return make_env([
        {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": "podcasts", "created_at": created},
    ])


@pytest.fixture
def dpage(monkeypatch, paused_env):
    fake = DraftPages()
    _patch_everywhere(monkeypatch, cs.read_public, fake)
    monkeypatch.setattr(cs, "read_public", fake)
    return fake


@pytest.fixture
def dw(paused_env, dpage, monkeypatch, tmp_path):
    import autoclip.post as postmod
    from test_selfheal_loop import PostStub  # noqa: F401
    from test_selfheal_loop import install_submit

    spy = PostSpy(dpage)
    _patch_everywhere(monkeypatch, postmod.post, spy)
    install_submit(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    return World(paused_env, tmp_path, dpage, spy)


@pytest.fixture
def dlive(dw):
    """Savvy is the best ranked campaign (its clip is the top pick), a second podcast campaign is behind it."""
    dw.campaign(SAVVY, SAVVY_TITLE, 90.0)
    dw.campaign(OTHER, OTHER_TITLE, 60.0)
    dw.savvy_clip = dw.clip(SAVVY, "ep12", 95.0)
    dw.other_clip = dw.clip(OTHER, "ep40", 70.0)
    return dw


# ================================================================================================================
# D2: hold
# ================================================================================================================
def test_D2_the_top_campaign_needs_draft_approval_so_the_account_posts_the_other_campaign(dlive):
    assert str(dlive.stage(dry=True)["clip"]) == dlive.savvy_clip, "setup: without the flag Savvy's clip is the top pick"
    dlive.page.draft(SAVVY)
    dlive.page.accepting(OTHER)
    out = dlive.stage("ig1")
    assert out["action"] == "post", out
    assert dlive.spy.paths == [dlive.paths[dlive.other_clip]]
    assert dlive.posted_campaigns() == [OTHER]
    assert dlive.clip_status(dlive.savvy_clip) == "ready"
    assert dlive.campaign_status(SAVVY) == "joined"
    import os

    assert os.path.exists(dlive.paths[dlive.savvy_clip]), "the clip file is kept"
    reading = cs.latest(dlive.env.conn, SAVVY)
    assert reading.accepting is False and reading.reason == DRAFT
    assert cs.latest(dlive.env.conn, OTHER).accepting is True


def test_D2_the_stored_draft_reading_holds_the_clips_for_every_account_without_any_page_read(dlive):
    dlive.put(SAVVY, False, 20, reason=DRAFT)
    dlive.put(OTHER, True, 20)
    for account in ("ig1", "ig2"):
        entry = dlive.plan()[account]
        assert entry["action"] == "would_post" and str(entry["clip"]) == dlive.other_clip, entry
    assert dlive.page.calls == []


def test_D2_a_stale_draft_reading_is_still_held_and_the_post_stage_does_not_re_read_it(dlive):
    dlive.put(SAVVY, False, 3 * 24 * 60, reason=DRAFT)
    dlive.put(OTHER, True, 10)
    dlive.page.accepting(SAVVY)  # the brand dropped the requirement, but nobody has looked since
    out = dlive.stage("ig1")
    assert out["action"] == "post" and dlive.posted_campaigns() == [OTHER]
    assert SAVVY not in dlive.page.calls
    assert dlive.clip_status(dlive.savvy_clip) == "ready"


def test_D2_only_the_held_clips_left_means_a_skip_that_says_campaign_paused(dlive):
    dlive.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (dlive.other_clip,))
    dlive.env.conn.commit()
    dlive.put(SAVVY, False, 20, reason=DRAFT)
    entry = dlive.plan()["ig1"]
    assert entry["action"] == "skip", entry
    assert "1 held: campaign paused" in entry["reason"].lower(), entry
    assert "draft" not in entry["reason"].lower(), "no new counter for draft approval"
    real = dlive.stage("ig1", dry=True)
    assert real["action"] == "skip" and str(real["reason"]) == entry["reason"]
    assert dlive.clip_status(dlive.savvy_clip) == "ready"


def test_D2_the_scout_sees_the_flag_then_the_brand_removes_it_and_the_clips_are_offered_again(dlive):
    listing = (listed_copy(dlive, SAVVY), listed_copy(dlive, OTHER))
    dlive.page.draft(SAVVY)
    run_scout(dlive, *listing, now=NOW)
    reading = cs.latest(dlive.env.conn, SAVVY)
    assert reading.accepting is False and reading.reason == DRAFT
    assert str(dlive.plan()["ig1"]["clip"]) == dlive.other_clip

    later = NOW + timedelta(hours=4)
    dlive.page.calls.clear()
    dlive.page.accepting(SAVVY)
    run_scout(dlive, *listing, now=later)
    assert SAVVY in dlive.page.calls, "a held campaign is re-read by the scout"
    assert cs.latest(dlive.env.conn, SAVVY).accepting is True
    entry = dlive.loop.plan_posts(dlive.env.conn, dlive.env.cfg, later)[0]
    assert entry["action"] == "would_post" and str(entry["clip"]) == dlive.savvy_clip, entry


def test_D2_a_held_draft_campaign_does_not_count_toward_the_clip_buffer_like_a_paused_one(dw):
    """Held clips of a draft campaign leave the account with nothing to post when they are all there is."""
    dw.campaign(SAVVY, SAVVY_TITLE, 90.0)
    clip = dw.clip(SAVVY, "ep1", 90.0)
    dw.put(SAVVY, False, 10, reason=DRAFT)
    out = dw.stage("ig1")
    assert out["action"] == "skip" and dw.posted_campaigns() == []
    assert dw.clip_status(clip) == "ready"


# ================================================================================================================
# D3: one notice per transition, with the reason
# ================================================================================================================
def test_D3_one_warning_event_and_one_owner_notice_with_the_reason(dlive):
    dlive.page.draft(SAVVY)
    dlive.stage("ig1")
    events = warning_events(dlive.env)
    assert len(events) == 1, events
    assert events[0].get("campaign_id") == SAVVY
    assert events[0].get("reason") == "needs draft approval"
    lines = notices(dlive.env)
    assert len(lines) == 1, needs_you_text(dlive.env.cfg)
    assert "needs draft approval" in lines[0].lower()


def test_D3_later_passes_and_the_scout_do_not_repeat_the_notice(dlive):
    dlive.page.draft(SAVVY)
    dlive.stage("ig1")
    later = NOW + timedelta(hours=3)
    dlive.page.now = later
    dlive.stage("ig2", now=later)
    run_scout(dlive, listed_copy(dlive, SAVVY), listed_copy(dlive, OTHER), now=NOW + timedelta(hours=6))
    assert len(notices(dlive.env)) == 1 and len(warning_events(dlive.env, SAVVY)) == 1


def test_D3_a_new_notice_comes_only_after_the_campaign_was_accepting_in_between(dlive):
    listing = (listed_copy(dlive, SAVVY), listed_copy(dlive, OTHER))
    steps = [("draft", 1), ("draft", 1), ("accepting", 1), ("accepting", 1), ("draft", 2), ("draft", 2)]
    for i, (state, expected) in enumerate(steps):
        getattr(dlive.page, state)(SAVVY)
        run_scout(dlive, *listing, now=NOW + timedelta(hours=3 * i))
        assert len(notices(dlive.env)) == expected, f"step {i} ({state}): {needs_you_text(dlive.env.cfg)}"
        assert len(warning_events(dlive.env, SAVVY)) == expected
    assert [e["reason"] for e in warning_events(dlive.env, SAVVY)] == [DRAFT, DRAFT]


def test_D3_moving_from_paused_to_needs_draft_approval_is_not_a_new_transition(dlive):
    listing = (listed_copy(dlive, SAVVY), listed_copy(dlive, OTHER))
    dlive.page.paused(SAVVY)
    run_scout(dlive, *listing, now=NOW)
    assert len(notices(dlive.env)) == 1
    dlive.page.draft(SAVVY)
    run_scout(dlive, *listing, now=NOW + timedelta(hours=3))
    assert cs.latest(dlive.env.conn, SAVVY).reason == DRAFT
    assert len(notices(dlive.env)) == 1 and len(warning_events(dlive.env, SAVVY)) == 1


def test_D3_the_post_stage_and_the_scout_share_one_notice_for_the_same_hold(dlive):
    dlive.page.draft(SAVVY)
    dlive.stage("ig1")
    run_scout(dlive, listed_copy(dlive, SAVVY), listed_copy(dlive, OTHER), now=NOW + timedelta(hours=2))
    assert len(notices(dlive.env)) == 1 and len(warning_events(dlive.env, SAVVY)) == 1


def test_D3_the_notice_reason_is_cut_to_the_same_length_rules_as_any_reading(dlive):
    dlive.page.draft(SAVVY)
    dlive.stage("ig1")
    (event,) = warning_events(dlive.env)
    assert len(str(event["reason"])) <= 200


# ================================================================================================================
# D4: the submit form
# ================================================================================================================
HEADING = "Submit a draft to Matchday FC for review"
DRAFT_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Campaign</title>
<style>[hidden]{display:none !important} #dlg{position:fixed;left:200px;top:40px;width:560px;background:#fff;border:1px solid #444;padding:20px}</style>
</head><body>
<h1>Matchday FC Clips</h1>
<p>Clip the best moments of the match. Your draft is reviewed by the brand before you post.</p>
__OPEN__
<div id="dlg" role="dialog" aria-modal="true" aria-labelledby="dlgh" __HIDDEN__>
  __HEAD__
  <label for="draftfile">Upload your draft video</label><br>
  <input id="draftfile" type="file" name="draft" accept="video/*">
  <p>MP4 or MOV, up to 100 MB.</p>
  <button id="send" type="button">__SEND__</button>
</div>
<script>
const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
beacon('load');
const open = document.getElementById('open');
if (open) open.addEventListener('click', () => { beacon('open_click'); document.getElementById('dlg').hidden = false; });
document.getElementById('draftfile').addEventListener('change', () => beacon('file_chosen'));
document.getElementById('send').addEventListener('click', () => beacon('press'));
</script></body></html>"""


class DraftSite(Site):
    """A campaign page whose submit form is the draft form: a file upload and no link input.

    variant   "modal":  a "Submit clip" button opens a dialog whose heading is "Submit a draft to <campaign> for review"
              "button": a "Submit a draft" button opens a dialog headed "Upload your video"
              "inline": no opening button; the heading and the file input are on the page from the start
    heading   the heading text (the rule is case insensitive)
    link      True adds a link input too: that is the ordinary form (a file input next to a link input is not a draft form)"""

    def __init__(self, variant: str = "modal", heading: str = HEADING, link: bool = False, **kw):
        super().__init__(**kw)
        self.variant, self.heading, self.link = variant, heading, link

    def html(self) -> str:
        if self.link:
            # the ordinary Content Rewards form (link input, checklist, box, Submit clip) with a draft heading and a
            # file input added: it is still the form that takes a link
            base = super().html()
            return base.replace('<h2 id="dlgh">Submit a clip</h2>',
                                f'<h2 id="dlgh">{self.heading}</h2><input type="file" name="extra">')
        if self.variant == "modal":
            opener, hidden, head, send = '<button id="open">Submit clip</button>', "hidden", f'<h2 id="dlgh">{self.heading}</h2>', "Send draft"
        elif self.variant == "button":
            opener, hidden, head, send = '<button id="open">Submit a draft</button>', "hidden", '<h2 id="dlgh">Upload your video</h2>', "Send"
        elif self.variant == "inline":
            opener, hidden, head, send = "", "", f'<h2 id="dlgh">{self.heading}</h2>', "Send draft"
        else:  # pragma: no cover
            raise ValueError(self.variant)
        return (DRAFT_PAGE.replace("__OPEN__", opener).replace("__HIDDEN__", hidden).replace("__HEAD__", head)
                .replace("__SEND__", send))


def run_draft(env, run_submit, make_post, site):
    pid = make_post()
    result, calls = run_submit(site, pid)
    return pid, result, calls


def assert_closed_for_draft(env, pid, result, site):
    rows = sub_rows(env, pid)
    assert [str(r[0]).lower() for r in rows] == ["expired"], f"one try, closed as expired: {rows}"
    assert str(result.status).lower() == "expired", result
    reasons = closing_reasons(env)
    assert any(r.startswith("campaign paused: needs draft approval") for r in reasons), (reasons, world_text(env, result)[:500])
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and reading.accepting is False and reading.reason == DRAFT, reading
    events = warning_events(env, "cr-1")
    assert len(events) == 1 and events[0].get("reason") == DRAFT, events
    lines = notices(env)
    assert len(lines) == 1 and "needs draft approval" in lines[0].lower(), lines
    assert site.all("press") == [] and site.all("file_chosen") == [], "the bot must not upload or send anything"
    assert site.posts == [], "no submission was posted to the marketplace"


@pytest.mark.parametrize("variant", ["modal", "button", "inline"])
def test_D4_the_draft_form_closes_the_submission_in_one_try(env, run_submit, make_post, variant):
    site = DraftSite(variant=variant)
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert_closed_for_draft(env, pid, result, site)
    assert len(calls) == 1, "one try"


@pytest.mark.parametrize("heading", ["SUBMIT A DRAFT TO MATCHDAY FC FOR REVIEW", "submit a draft to matchday fc for review",
                                     "Submit A Draft"])
def test_D4_the_phrase_is_matched_without_regard_to_case(env, run_submit, make_post, heading):
    site = DraftSite(variant="modal", heading=heading)
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert_closed_for_draft(env, pid, result, site)


def test_D4_the_draft_closure_is_not_retried_on_later_passes_of_the_loop(env, run_submit, make_post, monkeypatch):
    """The live fault: the bot reopened the page about once a minute for 30 minutes. Here the later passes of the real
    submit stage find the post already closed and never load the page again."""
    from datetime import datetime, timezone

    from autoclip import loop
    from realbrowser import patched_browser

    site = DraftSite(variant="modal")
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert_closed_for_draft(env, pid, result, site)
    loads = len(site.all("load"))
    assert loads >= 1
    before = failure_counters(env)
    rows = sub_rows(env, pid)
    base = datetime.now(timezone.utc)
    with patched_browser(monkeypatch, site):
        for k in range(1, 6):
            loop.submit_stage(env.conn, env.cfg, now=base + timedelta(minutes=k), post_id=pid)
    assert len(site.all("load")) == loads, "no further page load for this post"
    assert sub_rows(env, pid) == rows and len(rows) == 1
    assert failure_counters(env) == before
    assert len(warning_events(env, "cr-1")) == 1 and len(notices(env)) == 1


def test_D4_no_change_to_self_heal_signatures_failure_counters_or_account_events(env, run_submit, make_post):
    before = failure_counters(env)
    site = DraftSite(variant="modal")
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert_closed_for_draft(env, pid, result, site)
    assert failure_counters(env) == before
    assert env.rows("SELECT sig FROM fix_signatures") == []


def test_D4_a_second_submit_call_for_the_same_post_adds_nothing(env, run_submit, make_post):
    site = DraftSite(variant="modal")
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    again, calls2 = run_submit(DraftSite(variant="modal"), pid)
    assert [str(r[0]).lower() for r in sub_rows(env, pid)] == ["expired"]
    assert len(warning_events(env, "cr-1")) == 1 and len(notices(env)) == 1


def test_D4_a_form_with_a_link_input_is_not_the_draft_form_even_with_a_file_input_and_the_phrase(env, run_submit, make_post):
    site = DraftSite(link=True)
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert statuses(env, pid) == ["submitted"], (statuses(env, pid), getattr(result, "marketplace_ref", None))
    assert closing_reasons(env) == []
    assert warning_events(env) == [] and notices(env) == []
    latest = cs.latest(env.conn, "cr-1")
    assert latest is None or latest.accepting is True


def test_D4_the_ordinary_form_is_unchanged(env, run_submit, make_post):
    site = Site(box="styled")
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert statuses(env, pid) == ["submitted"], (statuses(env, pid), getattr(result, "marketplace_ref", None))
    assert closing_reasons(env) == [] and warning_events(env) == [] and notices(env) == []


# ================================================================================================================
# D6: other sources unchanged
# ================================================================================================================
@pytest.mark.parametrize("source", ["clipster", "vyro", "elev8or"])
def test_D6_other_sources_are_never_read_and_never_held_by_the_flag(dw, source):
    dw.campaign("cl-1", "Podcast Moments Show", 90.0, source=source)
    dw.clip("cl-1", "ep1", 90.0)
    before = dw.plan()["ig1"]
    dw.page.draft("cl-1")
    dw.put("cl-1", False, 10, DRAFT)
    after = dw.plan()["ig1"]
    assert (after["action"], after["clip"], after["reason"]) == (before["action"], before["clip"], before["reason"])
    dw.stage("ig1")
    assert dw.page.calls == [], f"no public page read for a {source} campaign"
    assert warning_events(dw.env) == [] and notices(dw.env) == []


def test_D6_a_campaign_with_no_flag_behaves_exactly_as_before(dlive):
    dlive.page.paused(SAVVY)
    dlive.page.accepting(OTHER)
    out = dlive.stage("ig1")
    assert out["action"] == "post" and dlive.posted_campaigns() == [OTHER]
    (event,) = warning_events(dlive.env)
    assert "paused" in str(event["reason"]).lower() and event["reason"] != DRAFT
    assert "needs draft approval" not in " ".join(notices(dlive.env)).lower()


def test_D6_an_accepting_page_without_the_flag_still_posts_the_top_clip(dlive):
    dlive.page.accepting(SAVVY)
    dlive.page.accepting(OTHER)
    out = dlive.stage("ig1")
    assert out["action"] == "post" and dlive.posted_campaigns() == [SAVVY]
    assert warning_events(dlive.env) == [] and notices(dlive.env) == []


def test_D6_the_paused_submit_closure_keeps_its_own_reason_text(env, run_submit, make_post):
    """The paused line on a normal form page still closes with the paused text, never with the draft reason."""
    from test_campaign_status_gaps_submit import PausedSite
    from autoclip.submit import window as swin

    site = PausedSite(lines=("Paused by the brand since Dec 15",), button="absent")
    pid, result, calls = run_draft(env, run_submit, make_post, site)
    assert closing_reasons(env) == []  # LI4: paused submit inside 30m window writes no final row
    hold = swin.intake_hold(env.conn, pid)
    assert hold is not None and "paused by the brand since dec 15" in str(hold[1]).lower(), hold  # LI4
    assert "needs draft approval" not in str(hold[1]).lower()  # LI4
    assert cs.latest(env.conn, "cr-1").reason != DRAFT
