"""Campaigns the owner never works for are never joined; rules with legal liability terms are the owner's to accept."""
from __future__ import annotations

import pytest

from autoclip import db, joinpolicy, loop
from autoclip.config import Config
from autoclip.scout import scoring
from autoclip.submit.contentrewards import join_needs_owner
from conftest import make_campaign


@pytest.mark.parametrize("title,brief,why", [
    ("TUCKER CARLSON CLIPPING", "Create short clips from the approved footage.", "politics"),
    ("Modo Rips Clipping", "Modo Rips is a new app.", "paid mystery packs"),
    ("GALA GLP-1", "Easy money posting weight loss animations.", "health claims"),
    ("Trench Runners", "Find memecoin trade clips.", "shares or investments"),
    ("Big Wins", "Clip the best casino moments.", "gambling or betting"),
    ("A show", "Comment from a second account under each post.", "engagement from second accounts"),
])
def test_topics_that_are_never_worked(title, brief, why):
    assert joinpolicy.topic(make_campaign(title=title, brief_text=brief)) == why


@pytest.mark.parametrize("title,brief", [
    ("Pokemon Clipping", "A campaign to clip content for an app that estimates Value of Pokemon Cards."),
    ("DopeBoyOli", "He motivates viewers to invest in themselves."),
    ("Warped Tour '27 - Presale Live", "Get paid per view."),
    ("Streamer", "Just Chatting and Chat Roulette chaos."),
    ("Show", "Do not include politics, gambling or drugs."),
])
def test_other_campaigns_are_left_alone(title, brief):
    assert joinpolicy.topic(make_campaign(title=title, brief_text=brief)) is None


def test_legal_terms_stop_the_click_and_the_work():
    text = "Clippers will be held liable for any breach. You agree to indemnify the brand."
    assert join_needs_owner(text)
    assert joinpolicy.legal(make_campaign(brief_text="Clip it."), text)
    assert join_needs_owner("Terms of service. Privacy. Join campaign.") is None


def _env(tmp_path):
    cfg = Config(home=tmp_path / "h", data_dir=tmp_path / "d")
    cfg.home.mkdir(parents=True, exist_ok=True)
    return cfg, db.connect(cfg)


def test_a_refused_campaign_is_not_joined_by_hand_either(tmp_path):
    cfg, conn = _env(tmp_path)
    db.save_campaign(conn, make_campaign(id="p", source="contentrewards", title="Election clips", status="open"), status="open")
    db.save_campaign(conn, make_campaign(id="k", source="contentrewards", title="Homes", status="open"), status="open")
    db.kv_set(conn, "never_join:k", "sells its stock")
    for cid, why in (("p", "politics"), ("k", "sells its stock")):
        c = db.get_campaign(conn, cid)
        assert loop.campaign_block(conn, c) == f"not allowed: {why}"
        assert loop._permanently_refused(loop.campaign_block(conn, c))
        assert loop.join_stage(conn, cfg, cid)["reason"] == f"not allowed: {why}"
        assert db.get_campaign(conn, cid).status == "open"


def test_campaigns_with_a_viewer_location_rule_are_blocked_until_rules_ok_then_come_after_the_others(tmp_path):
    cfg, conn = _env(tmp_path)
    plain = "Clip the best gaming moments of the stream and post them. " * 3
    db.save_campaign(conn, make_campaign(id="aud", source="contentrewards", score=9.0, status="open", ends_at=None,
                                         brief_text=plain + "50% US audience required."), status="open")
    db.save_campaign(conn, make_campaign(id="any", source="contentrewards", ends_at=None, score=1.0, status="open", brief_text=plain), status="open")
    # FR1-FR2: audience_demand is a permanent unfair-rule block, excluded from work_order.
    aud = db.get_campaign(conn, "aud")
    assert loop.campaign_block(conn, aud) == "unfair rules: audience_demand"
    assert loop._permanently_refused(loop.campaign_block(conn, aud))
    order = [c.id for _l, _r, c in loop.work_order(conn, cfg, accounts=[], no_account_filter=True)]
    assert order == ["any"]
    # FR4: rules_ok:<id> lifts the unfair-rules block for this campaign only; it still ranks after clean campaigns.
    db.kv_set(conn, "rules_ok:aud", "1")
    assert loop.campaign_block(conn, aud) is None
    order_after = [c.id for _l, _r, c in loop.work_order(conn, cfg, accounts=[], no_account_filter=True)]
    assert order_after == ["any", "aud"]


def test_a_country_that_owns_something_is_not_the_audience():
    assert scoring.geo_language_hits("Mad Honey", "Post our clips of Nepal's honey hunters.") == []
    assert scoring.geo_language_hits("Mad Honey", "Viewers from Nepal only.")


@pytest.mark.parametrize("status,left,reasons,worked", [
    ("joined", 800.0, ["budget_spent_over_85pct:86%"], True),
    ("joined", 100.0, ["budget_spent_over_85pct:98%"], False),
    ("open", 800.0, ["budget_spent_over_85pct:86%"], False),
    ("joined", 800.0, ["budget_spent_over_85pct:86%", "campaign_ended"], False),
])
def test_a_joined_campaign_is_worked_while_its_budget_still_pays(tmp_path, status, left, reasons, worked):
    cfg, conn = _env(tmp_path)
    c = make_campaign(id="m", source="contentrewards", ends_at=None, score=0.0, status=status,
                      score_factors={"gate_reasons": reasons, "budget_remaining": left, "score_ungated": 0.9})
    db.save_campaign(conn, c, status=status)
    assert bool(loop.work_order(conn, cfg, accounts=[], no_account_filter=True)) is worked
