"""An audience rule is a warning, not a refusal, and the daily join limit is 10 (ROUND-SPEC.md, Parts 1 to 3).

Written from the round specification and the public contract only: autoclip.requirements (unmet, blocking,
warnings, WARN_ONLY, CODES), autoclip.loop (campaign_block, pick_heavy_job, heavy_job, scan_clips, pick_clip,
post_stage, run), autoclip.scout (score, run), autoclip.remote (tick, format_status) and autoclip.rulelinks /
autoclip.memberrules (the stores a rule page and a member page arrive through). Nothing here reads the
implementation.

Situations simulated, each with real campaign wording the product already understands:
  * an audience rule alone ("60%+ Tier 1 audience.");
  * an audience rule together with a follower minimum, a required sound, a dedicated account, a music campaign;
  * an audience rule that only appears on a linked rule page;
  * an audience rule that only appears in the text of the member page of a joined campaign;
  * an audience rule next to a rule link that was not read, a live required sound flag, member rules not read.

Groups:
  1. requirements: WARN_ONLY, blocking, warnings, unmet unchanged (spec 1.1 to 1.4)
  2. loop.campaign_block (1.5)
  3. scout scoring and rescoring of a stored gated campaign (1.6)
  4. the campaign is joined, fetched, clipped, scanned, picked and posted (1.7)
  5. the status report: `warnings` and its line (2.1, 2.2)
  6. the daily join limit (3.1, 3.2)

Reading of the specification where it is open (marked ASSUMPTION where used):
  * "the next time stored rows are rescored" is a scout.run in which a source returns the campaign again: the stored
    row that was gated only by the audience gate comes back as "open" with a positive score;
  * a stored gated campaign whose reasons are not all cleared stays gated;
  * a value of max_joins_per_day that is a string, an empty string, null or a list is "not a number".
"""
from __future__ import annotations

import dataclasses
import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import make_campaign
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,  # noqa: F401
                     utcnow)  # utcnow: importing it installs the fixed midday clock (see conftest)
from test_join_gate_nospeech import (add_campaign, add_sources, drive, install_clip, install_fetch, job_cid, kv_set,
                                     seed_joins, use_settings)
from test_member_rules import MEMBER_CLEAN
from test_remote_visibility import NOW, errors_of, fmt, lines_of, overlay, plan_of, world  # noqa: F401
from test_requirements_check import (BASE_BRIEF, CLEAN_BRIEF, CLEAN_TITLE, FAR_END, camp, cfg, clip, frozen,  # noqa: F401
                                     loop, now, order, req, req_reasons, scored, stored, wrap)
from test_rule_links import EMIRU, RULES_TEXT, ok_get, page, put_campaign, store_pages
from test_skipped_clip_reasons import ACTIVE, acct

USES_MEMBER_RULES = True  # conftest: this module gets the real memberrules.needed (a joined campaign needs its member text)

AUD = "60%+ Tier 1 audience."
AUD_OTHER = ["80%+ Tier 1 audience.", "Minimum 70%+ tier 1 audience required."]
FOLLOWERS = "Account must be at least 30 days old."  # CR12: account-age demand still produces account_minimum
SOUND = "Official sound at 100% volume."
DEDICATED = "Post on a dedicated account."
AUD_CODE = "audience_requirement"
UNFAIR_AUD = "unfair rules: audience_demand"


def allow_rules(conn, cid: str) -> None:
    from autoclip import db

    db.kv_set(conn, f"rules_ok:{cid}", "1")
BOTH = ["instagram", "youtube"]


def brief_of(*lines: str) -> str:
    return " ".join([BASE_BRIEF, *lines]).strip()


def mr():
    return importlib.import_module("autoclip.memberrules")


def rl():
    return importlib.import_module("autoclip.rulelinks")


# ----------------------------------------------------------------------------------------------------------------
# the world of the loop tests
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10, clip_buffer=8)
    return e


def put_brief(env, cid: str, brief: str, score: float = 50.0, status: str = "picked", kind: str = "clipping", **over):
    """A campaign every account of the fleet can work on, with this brief. A joined one also has clean member text."""
    c = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=f"Podcast Show {cid}",
                      kind=kind, brief_text=brief, platforms=list(BOTH), cpm_by_platform={p: 3.0 for p in BOTH},
                      score=float(score), ends_at=FAR_END, **over)
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
    env.conn.commit()
    if status == "joined":
        mr().store(env.conn, cid, MEMBER_CLEAN, NOW)
    return c


def install_join(monkeypatch, statuses=None, default="joined"):
    """contentrewards.join_campaign replaced by a stub that answers like a real join: with the member page text."""
    import autoclip.submit.contentrewards as cr

    state = {"urls": [], "ids": []}

    def join_campaign(*a, **k):
        url = next(x for x in [*a, *k.values()] if isinstance(x, str) and x.startswith("http"))
        cid = str(url).rsplit("/", 1)[-1]
        state["urls"].append(url)
        state["ids"].append(cid)
        return SimpleNamespace(status=(statuses or {}).get(cid, default), footage_urls=[], detail="stub",
                               member_text=MEMBER_CLEAN)

    monkeypatch.setattr(cr, "join_campaign", join_campaign)
    return state


def add_joined(env, cid: str, score: float = 50.0):
    """A joined campaign whose member page was read (clean), so only footage decides what happens next."""
    add_campaign(env, cid, score, status="joined")
    mr().store(env.conn, cid, MEMBER_CLEAN, NOW)


def blk(env, loop, cid: str, now=NOW):
    return loop.campaign_block(env.conn, stored(env, cid), now)


# ================================================================================================================
# 1. requirements: WARN_ONLY, blocking, warnings
# ================================================================================================================
def test_1_1_warn_only_is_exactly_the_audience_code_as_a_tuple(req):
    assert req.WARN_ONLY == (AUD_CODE,)
    assert isinstance(req.WARN_ONLY, tuple)
    assert set(req.WARN_ONLY) <= set(req.CODES), "a warn only code is a code of the checker"


def test_1_1_no_other_code_is_warn_only(req):
    others = [c for c in req.CODES if c != AUD_CODE]
    assert others, "setup: there are other codes"
    assert not set(others) & set(req.WARN_ONLY)


def test_1_2_an_audience_rule_alone_blocks_nothing_and_is_a_warning(req):
    c = camp(brief=wrap(AUD))
    assert req.blocking(c) == []
    assert req.warnings(c) == [AUD_CODE]


@pytest.mark.parametrize("line", [AUD, *AUD_OTHER])
def test_1_2_every_audience_wording_is_a_warning_in_a_longer_brief(req, line):
    c = camp(brief=wrap(line))
    assert req.blocking(c) == [], line
    assert req.warnings(c) == [AUD_CODE], line


def test_1_2_an_audience_rule_next_to_a_follower_minimum_leaves_only_the_minimum_blocking(req):
    c = camp(brief=wrap(f"{FOLLOWERS} {AUD}"))
    assert req.blocking(c) == ["account_minimum"]
    assert req.warnings(c) == [AUD_CODE]


def test_1_2_blocking_keeps_the_fixed_order_of_the_other_codes(req):
    c = camp(brief=wrap(" ".join([FOLLOWERS, AUD, DEDICATED, SOUND])), kind="music")
    assert req.unmet(c) == ["required_sound", "music_campaign", "dedicated_account", AUD_CODE, "account_minimum"]
    assert req.blocking(c) == ["required_sound", "music_campaign", "dedicated_account", "account_minimum"]
    assert req.warnings(c) == [AUD_CODE]


def test_1_2_a_campaign_with_no_rule_at_all_has_neither(req):
    c = camp()
    assert req.unmet(c) == []
    assert req.blocking(c) == [] and req.warnings(c) == []


def test_1_2_a_blocking_code_alone_is_blocking_and_not_a_warning(req):
    c = camp(brief=wrap(SOUND))
    assert req.blocking(c) == ["required_sound"]
    assert req.warnings(c) == []


def test_1_2_the_kind_of_a_music_campaign_still_blocks(req):
    c = camp(kind="music", brief=wrap(AUD))
    assert req.blocking(c) == ["music_campaign"]
    assert req.warnings(c) == [AUD_CODE]


def test_1_3_an_audience_rule_found_only_in_the_extra_text_is_a_warning(req):
    c = camp()
    assert req.blocking(c, extra_text=AUD) == []
    assert req.warnings(c, extra_text=AUD) == [AUD_CODE]
    assert req.warnings(c) == [], "control: without the extra text there is nothing"
    assert req.warnings(c, extra_text="") == []


def test_1_2_a_blocking_code_found_only_in_the_extra_text_is_blocking(req):
    c = camp(brief=wrap(AUD))
    assert req.blocking(c, extra_text=SOUND) == ["required_sound"]
    assert req.blocking(c, SOUND) == ["required_sound"] or req.blocking(c, extra_text=SOUND) == ["required_sound"]
    assert req.warnings(c, extra_text=SOUND) == [AUD_CODE]


def test_1_2_extra_text_with_both_kinds_of_rule_splits_them(req):
    c = camp(brief=wrap(DEDICATED))
    extra = f"{RULES_TEXT} {FOLLOWERS} {AUD}"
    assert req.unmet(c, extra_text=extra) == ["dedicated_account", AUD_CODE, "account_minimum"]
    assert req.blocking(c, extra_text=extra) == ["dedicated_account", "account_minimum"]
    assert req.warnings(c, extra_text=extra) == [AUD_CODE]


def test_1_2_and_1_3_the_audience_rule_is_not_listed_twice_when_brief_and_extra_text_both_say_it(req):
    c = camp(brief=wrap(AUD))
    assert req.warnings(c, extra_text=AUD) == [AUD_CODE]
    assert req.blocking(c, extra_text=AUD) == []


@pytest.mark.parametrize("brief", [
    "Clip the best moments of the podcast. Minimum 2,000 followers.",
    f"{CLEAN_BRIEF} {AUD}",
    f"{CLEAN_BRIEF} {SOUND} {AUD}",
    f"{CLEAN_BRIEF} {DEDICATED}",
    f"{CLEAN_BRIEF} {AUD} {FOLLOWERS} {DEDICATED}",
    CLEAN_BRIEF,
])
def test_1_2_and_1_3_blocking_and_warnings_split_unmet_in_its_order(req, brief):
    c = camp(brief=brief)
    got = req.unmet(c)
    assert req.blocking(c) == [x for x in got if x != AUD_CODE]
    assert req.warnings(c) == [x for x in got if x == AUD_CODE]
    assert sorted(req.blocking(c) + req.warnings(c)) == sorted(got), "together they are unmet, nothing lost"


def test_1_4_unmet_still_lists_the_audience_code(req):
    assert req.unmet(camp(brief=wrap(AUD))) == [AUD_CODE]
    assert req.unmet(camp(brief=wrap(f"{FOLLOWERS} {AUD}"))) == [AUD_CODE, "account_minimum"]
    assert req.unmet(camp(), extra_text=AUD) == [AUD_CODE]
    assert AUD_CODE in req.CODES


def test_1_2_and_1_3_the_functions_are_pure_and_return_fresh_lists(req, guards):
    c = camp(brief=wrap(f"{AUD} {FOLLOWERS}"))
    before = dataclasses.asdict(c)
    first_b, first_w = req.blocking(c), req.warnings(c)
    first_b.append("tampered")
    first_w.append("tampered")
    assert req.blocking(c) == ["account_minimum"] and req.warnings(c) == [AUD_CODE]
    assert dataclasses.asdict(c) == before
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 2. loop.campaign_block (1.5)
# ================================================================================================================
@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_1_5_a_campaign_with_only_an_audience_rule_in_its_brief_is_blocked_until_rules_ok(env, loop, now, status):
    put_brief(env, "cr-aud", brief_of(AUD), status=status)
    assert blk(env, loop, "cr-aud", now) == UNFAIR_AUD
    assert loop.campaign_block(env.conn, stored(env, "cr-aud")) == UNFAIR_AUD, "now is optional"
    allow_rules(env.conn, "cr-aud")
    assert blk(env, loop, "cr-aud", now) is None
    assert loop.campaign_block(env.conn, stored(env, "cr-aud")) is None


@pytest.mark.parametrize("line", AUD_OTHER)
def test_1_5_other_wordings_of_the_audience_rule_block_until_rules_ok(env, loop, now, line):
    put_brief(env, "cr-aud", brief_of(line))
    assert blk(env, loop, "cr-aud", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-aud")
    assert blk(env, loop, "cr-aud", now) is None


def test_1_5_an_audience_rule_inside_a_realistic_longer_brief_blocks_until_rules_ok(env, loop, now):
    put_brief(env, "cr-aud", "Earn $2 per 1,000 views clipping the podcast. " + AUD + " Post on Reels or Shorts. "
                             "Read the rules before you post.")
    assert blk(env, loop, "cr-aud", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-aud")
    assert blk(env, loop, "cr-aud", now) is None


def test_1_5_a_follower_minimum_still_refuses_and_the_reason_never_names_the_audience(env, loop, now):
    put_brief(env, "cr-min", brief_of(FOLLOWERS))
    assert blk(env, loop, "cr-min", now) == "requirements: account_minimum", "control: unchanged"
    put_brief(env, "cr-both", brief_of(FOLLOWERS, AUD))
    assert blk(env, loop, "cr-both", now) == "requirements: account_minimum"
    put_brief(env, "cr-both2", brief_of(AUD, FOLLOWERS))
    assert blk(env, loop, "cr-both2", now) == "requirements: account_minimum"


def test_1_5_the_reason_lists_only_the_blocking_codes_in_order(env, loop, now):
    put_brief(env, "cr-many", brief_of(FOLLOWERS, AUD, DEDICATED, SOUND), kind="music")
    reason = blk(env, loop, "cr-many", now)
    assert reason == "requirements: required_sound, music_campaign, dedicated_account, account_minimum"
    assert AUD_CODE not in reason
    put_brief(env, "cr-two", brief_of(AUD, SOUND))
    assert blk(env, loop, "cr-two", now) == "requirements: required_sound"


@pytest.mark.parametrize("status", ["new", "open", "picked", "joined", "gated", "done"])
def test_1_5_the_answer_does_not_depend_on_the_campaign_status(env, loop, now, status):
    put_brief(env, "cr-aud", brief_of(AUD), status=status)
    put_brief(env, "cr-min", brief_of(AUD, FOLLOWERS), status=status)
    assert blk(env, loop, "cr-aud", now) == UNFAIR_AUD
    assert blk(env, loop, "cr-min", now) == "requirements: account_minimum"
    allow_rules(env.conn, "cr-aud")
    assert blk(env, loop, "cr-aud", now) is None
    assert blk(env, loop, "cr-min", now) == "requirements: account_minimum"


def test_1_5_an_audience_rule_only_on_a_linked_rule_page_blocks_until_rules_ok(env, loop, now):
    put_brief(env, "cr-page", brief_of(f"Rules: {EMIRU}"))
    rl().refresh(env.conn, stored(env, "cr-page"), NOW, get=ok_get(**{EMIRU: page(text=RULES_TEXT + " " + AUD)}))
    assert rl().unread(env.conn, stored(env, "cr-page")) == [], "setup: the page was read"
    assert AUD in rl().text(env.conn, stored(env, "cr-page")), "setup: the audience rule is on the page"
    assert blk(env, loop, "cr-page", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-page")
    assert blk(env, loop, "cr-page", now) is None


def test_1_5_a_follower_minimum_next_to_the_audience_rule_on_a_linked_page_still_refuses(env, loop, now):
    put_brief(env, "cr-page", brief_of(f"Rules: {EMIRU}"))
    rl().refresh(env.conn, stored(env, "cr-page"), NOW,
                 get=ok_get(**{EMIRU: page(text=RULES_TEXT + " " + AUD + " " + FOLLOWERS)}))
    assert blk(env, loop, "cr-page", now) == "requirements: account_minimum"


def test_1_5_a_sound_rule_and_an_audience_rule_on_the_page_refuse_for_the_sound_only(env, loop, now):
    put_brief(env, "cr-page", brief_of(f"Rules: {EMIRU}"))
    rl().refresh(env.conn, stored(env, "cr-page"), NOW,
                 get=ok_get(**{EMIRU: page(text=RULES_TEXT + " " + SOUND + " " + AUD)}))
    assert blk(env, loop, "cr-page", now) == "requirements: required_sound"


def test_1_5_an_audience_rule_in_the_brief_and_a_blocking_rule_on_the_page_list_the_blocking_one(env, loop, now):
    put_brief(env, "cr-page", brief_of(AUD, DEDICATED, f"Rules: {EMIRU}"))
    rl().refresh(env.conn, stored(env, "cr-page"), NOW, get=ok_get(**{EMIRU: page(text=RULES_TEXT + " " + SOUND)}))
    assert blk(env, loop, "cr-page", now) == "requirements: required_sound, dedicated_account"


def test_1_5_an_audience_rule_only_in_the_member_page_text_blocks_until_rules_ok(env, loop, now):
    put_brief(env, "cr-mem", brief_of(), status="joined")
    mr().store(env.conn, "cr-mem", MEMBER_CLEAN + " " + AUD, NOW)
    assert blk(env, loop, "cr-mem", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-mem")
    assert blk(env, loop, "cr-mem", now) is None


def test_1_5_a_follower_minimum_next_to_the_audience_rule_in_the_member_text_still_refuses(env, loop, now):
    put_brief(env, "cr-mem", brief_of(), status="joined")
    mr().store(env.conn, "cr-mem", MEMBER_CLEAN + " " + AUD + " " + FOLLOWERS, NOW)
    assert blk(env, loop, "cr-mem", now) == "requirements: account_minimum"
    mr().store(env.conn, "cr-mem", MEMBER_CLEAN + " " + SOUND + " " + AUD, NOW)
    assert blk(env, loop, "cr-mem", now) == "requirements: required_sound"


def test_1_5_brief_page_and_member_text_are_judged_together_without_the_audience_code(env, loop, now):
    put_brief(env, "cr-all", brief_of(AUD, f"Rules: {EMIRU}"), status="joined")
    rl().refresh(env.conn, stored(env, "cr-all"), NOW, get=ok_get(**{EMIRU: page(text=RULES_TEXT + " " + SOUND)}))
    mr().store(env.conn, "cr-all", MEMBER_CLEAN + " " + DEDICATED + " " + AUD, NOW)
    assert blk(env, loop, "cr-all", now) == "requirements: required_sound, dedicated_account"


def test_1_5_the_later_checks_still_apply_to_a_campaign_with_an_audience_rule(env, loop, now):
    from autoclip import db

    # a rule link that was not read: FR2 blocks before unread rule link, FR4 exposes the unread link
    put_brief(env, "cr-unread", brief_of(AUD, f"Rules: {EMIRU}"))
    assert blk(env, loop, "cr-unread", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-unread")
    assert blk(env, loop, "cr-unread", now) == f"rules link not read: {EMIRU}"
    # member rules that were not read (a joined Content Rewards campaign with nothing stored)
    put_brief(env, "cr-nomem", brief_of(AUD), status="joined")
    env.conn.execute("DELETE FROM kv WHERE key=?", ("memberrules:cr-nomem",))
    env.conn.commit()
    assert blk(env, loop, "cr-nomem", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-nomem")
    assert blk(env, loop, "cr-nomem", now) == "member rules not read"
    # a live required sound flag
    put_brief(env, "cr-flag", brief_of(AUD))
    db.kv_set(env.conn, "requires_sound:cr-flag", (now - timedelta(hours=2)).isoformat())
    assert blk(env, loop, "cr-flag", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-flag")
    assert blk(env, loop, "cr-flag", now) == "required sound"


def test_1_5_an_expired_sound_flag_leaves_the_audience_campaign_free_after_rules_ok(env, loop, now):
    from autoclip import db

    put_brief(env, "cr-flag", brief_of(AUD))
    db.kv_set(env.conn, "requires_sound:cr-flag", (now - timedelta(days=8)).isoformat())
    assert blk(env, loop, "cr-flag", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-flag")
    assert blk(env, loop, "cr-flag", now) is None


def test_1_5_campaign_block_changes_nothing_for_an_audience_campaign(env, loop, now):
    put_brief(env, "cr-aud", brief_of(AUD))
    before = (env.rows("SELECT * FROM kv ORDER BY key"), env.rows("SELECT * FROM campaigns ORDER BY id"))
    blk(env, loop, "cr-aud", now)
    assert (env.rows("SELECT * FROM kv ORDER BY key"), env.rows("SELECT * FROM campaigns ORDER BY id")) == before


def test_1_5_a_campaign_that_is_not_stored_is_judged_the_same_way(env, loop, now):
    c_aud = make_campaign(brief_text=brief_of(AUD))
    assert loop.campaign_block(env.conn, c_aud, now) == UNFAIR_AUD
    allow_rules(env.conn, c_aud.id)
    assert loop.campaign_block(env.conn, c_aud, now) is None
    got = loop.campaign_block(env.conn, make_campaign(brief_text=brief_of(AUD, FOLLOWERS)), now)
    assert got == "requirements: account_minimum"


# ================================================================================================================
# 3. scout scoring (1.6)
# ================================================================================================================
def test_1_6_an_audience_rule_alone_is_not_gated_and_scores(cfg):
    c = scored(cfg, brief_text=wrap(AUD))
    assert c.score > 0, c.score_factors
    assert not c.score_factors.get("gated"), c.score_factors
    assert req_reasons(c) == []
    assert "requirements_unmet:audience_requirement" not in c.score_factors.get("gate_reasons", [])


@pytest.mark.parametrize("line", AUD_OTHER)
def test_1_6_other_wordings_are_not_gated_either(cfg, line):
    c = scored(cfg, brief_text=wrap(line))
    assert c.score > 0 and not c.score_factors.get("gated")
    assert req_reasons(c) == []


def test_1_6_the_gate_of_a_follower_minimum_is_unchanged_and_names_no_audience_gate(cfg):
    c = scored(cfg, brief_text=wrap(f"{FOLLOWERS} {AUD}"))
    assert c.score == 0.0 and c.score_factors["gated"] is True
    assert req_reasons(c) == ["requirements_unmet:account_minimum"]


def test_1_6_every_other_code_still_gets_its_gate_in_order_and_the_audience_gets_none(cfg):
    c = scored(cfg, brief_text=wrap(f"{SOUND} {DEDICATED} {AUD}"), kind="music")
    assert c.score == 0.0 and c.score_factors["gated"] is True
    assert req_reasons(c) == ["requirements_unmet:required_sound", "requirements_unmet:music_campaign",
                              "requirements_unmet:dedicated_account"]


def test_1_6_the_other_hard_gates_still_apply_to_an_audience_campaign(cfg):
    c = scored(cfg, brief_text=wrap(AUD), cpm_by_platform={})
    assert c.score == 0.0 and c.score_factors["gated"] is True
    assert "no_payout_rate" in c.score_factors["gate_reasons"]
    assert req_reasons(c) == []


def test_1_6_scoring_an_audience_campaign_does_not_change_the_campaign_it_was_given(cfg):
    from autoclip import scout

    c = make_campaign(brief_text=wrap(AUD))
    before = dataclasses.asdict(c)
    out = scout.score(c, cfg)
    assert out.score > 0
    assert dataclasses.asdict(c) == before


class Source:
    """A scout source that returns the campaigns it is given, a fresh copy each time."""

    def __init__(self, *campaigns, name: str = "stub") -> None:
        self.name, self.campaigns = name, campaigns

    def fetch(self, ctx):
        return [dataclasses.replace(c) for c in self.campaigns]


SCOUT_NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def run_scout(env, *campaigns):
    from autoclip import scout

    client = SimpleNamespace(request_count=0, close=lambda: None, tripped=None)
    return scout.run(env.conn, env.cfg, adapters=[Source(*campaigns)], client=client, now=SCOUT_NOW)


def save_gated(env, c, reasons):
    from autoclip import db

    gated = dataclasses.replace(c, score=0.0, score_factors={"gated": True, "gate_reasons": list(reasons)})
    db.save_campaign(env.conn, gated, status="gated")
    assert db.get_campaign(env.conn, c.id).status == "gated", "setup: it is stored as gated"


def status_of(env, cid: str) -> str:
    from autoclip import db

    return db.get_campaign(env.conn, cid).status


def test_1_6_a_new_audience_campaign_found_by_the_scout_is_stored_and_not_gated(make_env):
    env = make_env()
    c = make_campaign(id="cr-new", brief_text=wrap(AUD))
    ranked = run_scout(env, c)
    from autoclip import db

    got = db.get_campaign(env.conn, "cr-new")
    assert got is not None and got.status != "gated" and got.score > 0, (got.status, got.score)
    assert [r.id for r in ranked] == ["cr-new"] and ranked[0].score > 0
    assert not ranked[0].score_factors.get("gated")


def test_1_6_a_campaign_stored_as_gated_only_for_the_audience_gate_is_open_again_after_a_rescore(make_env):
    env = make_env()
    c = make_campaign(id="cr-old", brief_text=wrap(AUD))
    save_gated(env, c, ["requirements_unmet:audience_requirement"])
    run_scout(env, c)
    from autoclip import db

    got = db.get_campaign(env.conn, "cr-old")
    assert got.status == "open", got.status
    assert got.score > 0 and not got.score_factors.get("gated"), got.score_factors
    assert "requirements_unmet:audience_requirement" not in got.score_factors.get("gate_reasons", [])


def test_1_6_the_reopened_campaign_is_offered_to_the_picker_again(make_env, monkeypatch, public):
    from autoclip import loop

    public.result = False
    env = make_env(loop_accounts())
    use_settings(env, top_n_campaigns=10, clip_buffer=8)
    c = make_campaign(id="cr-old", brief_text=wrap(AUD), ends_at=FAR_END, platforms=list(BOTH),
                      cpm_by_platform={p: 3.0 for p in BOTH})
    save_gated(env, c, ["requirements_unmet:audience_requirement"])
    assert loop.pick_heavy_job(env.conn, env.cfg, SCOUT_NOW) is None, "setup: a gated campaign is never worked"
    run_scout(env, c)  # the real scout; the loop stages are neutralized only afterwards (that helper stubs scout.run)
    assert status_of(env, "cr-old") != "gated", "after the real scout ran the stored campaign is no longer gated (spec 1.6)"
    neutralize_stages(monkeypatch)
    assert loop.pick_heavy_job(env.conn, env.cfg, SCOUT_NOW) is None, "FR2 blocks unfair audience_demand until rules_ok"
    allow_rules(env.conn, "cr-old")
    job = loop.pick_heavy_job(env.conn, env.cfg, SCOUT_NOW)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-old", job


def test_1_6_a_gated_campaign_with_another_unmet_requirement_stays_gated(make_env):
    env = make_env()
    c = make_campaign(id="cr-min", brief_text=wrap(f"{FOLLOWERS} {AUD}"))
    save_gated(env, c, ["requirements_unmet:audience_requirement", "requirements_unmet:account_minimum"])
    run_scout(env, c)
    from autoclip import db

    got = db.get_campaign(env.conn, "cr-min")
    assert got.status == "gated", got.status
    assert got.score == 0.0
    assert [g for g in got.score_factors["gate_reasons"] if g.startswith("requirements_unmet:")] == \
        ["requirements_unmet:account_minimum"]


def test_1_6_a_gated_campaign_with_a_follower_minimum_and_no_audience_rule_is_not_touched(make_env):
    env = make_env()
    c = make_campaign(id="cr-min", brief_text=wrap(FOLLOWERS))
    save_gated(env, c, ["requirements_unmet:account_minimum"])
    run_scout(env, c)
    assert status_of(env, "cr-min") == "gated"


def test_1_6_a_gated_campaign_with_no_payout_rate_stays_gated_even_with_an_audience_rule(make_env):
    env = make_env()
    c = make_campaign(id="cr-nopay", brief_text=wrap(AUD), cpm_by_platform={})
    save_gated(env, c, ["no_payout_rate", "requirements_unmet:audience_requirement"])
    run_scout(env, c)
    from autoclip import db

    got = db.get_campaign(env.conn, "cr-nopay")
    assert got.status == "gated" and got.score == 0.0
    assert "no_payout_rate" in got.score_factors["gate_reasons"]


def test_1_6_a_joined_audience_campaign_stays_joined_after_a_rescore(make_env):
    from autoclip import db

    env = make_env()
    c = make_campaign(id="cr-joined", brief_text=wrap(AUD))
    db.save_campaign(env.conn, c, status="joined")
    run_scout(env, c)
    assert status_of(env, "cr-joined") == "joined"


# ================================================================================================================
# 4. the campaign is worked and its clips are posted (1.7)
# ================================================================================================================
def test_1_7_an_open_audience_campaign_is_blocked_until_rules_ok_and_a_follower_campaign_is_never_joined(env, loop, now):
    put_brief(env, "cr-aud", brief_of(AUD), score=40.0, status="open")
    put_brief(env, "cr-min", brief_of(FOLLOWERS), score=90.0, status="open")
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    allow_rules(env.conn, "cr-aud")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-aud", job


def test_1_7_an_audience_campaign_is_excluded_until_rules_ok_then_joined_after_clean_campaigns(env, loop, now):
    """FR2 excludes audience_demand from work order; FR4 lets rules_ok work it behind clean campaigns."""
    put_brief(env, "cr-aud", brief_of(AUD), score=95.0, status="open")
    put_brief(env, "cr-other", brief_of(), score=40.0, status="open")
    put_brief(env, "cr-last", brief_of(), score=5.0, status="open")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-other", job
    env.conn.execute("DELETE FROM campaigns WHERE id=?", ("cr-other",))
    env.conn.commit()
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-last", job
    env.conn.execute("DELETE FROM campaigns WHERE id=?", ("cr-last",))
    env.conn.commit()
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    allow_rules(env.conn, "cr-aud")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-aud", job


def test_1_7_a_joined_audience_campaign_without_footage_is_fetched_only_after_rules_ok(env, loop, now):
    put_brief(env, "cr-aud", brief_of(AUD), score=90.0, status="joined")
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    allow_rules(env.conn, "cr-aud")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-aud", job


def test_1_7_the_footage_of_an_audience_campaign_is_clipped_only_after_rules_ok(env, loop, now):
    put_brief(env, "cr-aud", brief_of(AUD), score=90.0, status="joined")
    add_sources(env, "cr-aud", 2)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    allow_rules(env.conn, "cr-aud")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip", job
    source, campaign = job[1]
    assert campaign.id == "cr-aud" and source.sha256 == "cr-aud-src0"


def test_1_7_the_heavy_job_skips_audience_campaign_until_rules_ok_then_joins_fetches_and_clips(env, loop, tmp_path, monkeypatch):
    put_brief(env, "cr-aud", brief_of(AUD), score=90.0, status="open")
    joins = install_join(monkeypatch)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert joins["ids"] == [] and fetches["ids"] == [] and clips["shas"] == []
    allow_rules(env.conn, "cr-aud")
    for _ in range(6):
        loop.heavy_job(env.cfg)
    assert joins["ids"] == ["cr-aud"], joins
    assert fetches["ids"] == ["cr-aud"], fetches
    assert clips["shas"] == ["cr-aud-src0"], clips


def test_1_7_the_heavy_job_does_nothing_for_a_follower_campaign_control(env, loop, tmp_path, monkeypatch):
    put_brief(env, "cr-min", brief_of(AUD, FOLLOWERS), score=90.0, status="open")
    joins = install_join(monkeypatch)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    for _ in range(6):
        loop.heavy_job(env.cfg)
    assert joins["ids"] == [] and fetches["ids"] == [] and clips["shas"] == []


def test_1_7_a_ready_clip_of_an_audience_campaign_is_posted_only_after_rules_ok(env, loop, now, tmp_path):
    put_brief(env, "cr-aud", brief_of(AUD), score=60.0)
    only = clip(env, tmp_path, "cr-aud", "a", 80.0)
    assert order(env, loop, now) == []
    allow_rules(env.conn, "cr-aud")
    assert order(env, loop, now) == [only]


def test_1_7_a_ready_clip_of_a_joined_audience_campaign_is_posted_only_after_rules_ok(env, loop, now, tmp_path):
    put_brief(env, "cr-aud", brief_of(AUD), score=60.0, status="joined")
    only = clip(env, tmp_path, "cr-aud", "a", 80.0)
    assert order(env, loop, now) == []
    allow_rules(env.conn, "cr-aud")
    assert order(env, loop, now) == [only]


@pytest.mark.parametrize("platform, account", [("instagram", "ig1"), ("youtube", "yt1")])
def test_1_7_every_account_of_the_fleet_posts_the_clip_of_an_audience_campaign_after_rules_ok(env, loop, now, tmp_path,
                                                                                              platform, account):
    put_brief(env, "cr-aud", brief_of(AUD), score=60.0)
    only = clip(env, tmp_path, "cr-aud", "a", 80.0, platform=platform)
    assert order(env, loop, now, account=account) == []
    allow_rules(env.conn, "cr-aud")
    assert order(env, loop, now, account=account) == [only]


def test_1_7_the_clip_of_a_follower_campaign_is_still_not_posted_while_an_approved_audience_clip_is(env, loop, now, tmp_path):
    put_brief(env, "cr-min", brief_of(AUD, FOLLOWERS), score=90.0)
    put_brief(env, "cr-aud", brief_of(AUD), score=40.0)
    refused = clip(env, tmp_path, "cr-min", "a", 95.0)
    offered = clip(env, tmp_path, "cr-aud", "a", 60.0)
    assert order(env, loop, now) == []
    allow_rules(env.conn, "cr-aud")
    assert order(env, loop, now) == [offered], f"the refused clip {refused} is never chosen"


def test_1_7_audience_clips_are_skipped_until_rules_ok_then_keep_score_order(env, loop, now, tmp_path):
    put_brief(env, "cr-a", brief_of(AUD), score=90.0)
    put_brief(env, "cr-b", brief_of(), score=40.0)
    top = clip(env, tmp_path, "cr-a", "a", 95.0)
    low = clip(env, tmp_path, "cr-b", "a", 60.0)
    assert order(env, loop, now) == [low], "FR2 keeps unapproved audience clips out of the order"
    env.conn.execute("UPDATE clips SET status='ready' WHERE id IN (?, ?)", (top, low))
    env.conn.commit()
    allow_rules(env.conn, "cr-a")
    assert order(env, loop, now) == [top, low], "once approved by rules_ok, score order applies"


def test_1_7_a_real_loop_pass_skips_audience_campaign_until_rules_ok_then_posts(env, now, tmp_path, monkeypatch):
    put_brief(env, "cr-aud", brief_of(AUD), score=90.0)
    clip(env, tmp_path, "cr-aud", "a", 95.0)
    spy = install_post_spy(monkeypatch)
    for _ in range(3):
        run_loop_once(env)
    assert spy.calls == [], "FR2 blocks posting until rules_ok"
    allow_rules(env.conn, "cr-aud")
    for _ in range(3):
        run_loop_once(env)
    assert len(spy.calls) >= 1, "after rules_ok the clip goes out"
    assert all("cr-aud-a" in str(c["video_path"]) for c in spy.calls), [str(c["video_path"]) for c in spy.calls]


def test_1_7_a_real_loop_pass_still_does_not_post_a_follower_campaign_control(env, now, tmp_path, monkeypatch):
    put_brief(env, "cr-min", brief_of(AUD, FOLLOWERS), score=90.0)
    clip(env, tmp_path, "cr-min", "a", 95.0)
    spy = install_post_spy(monkeypatch)
    for _ in range(3):
        run_loop_once(env)
    assert spy.calls == []


def test_1_7_scan_clips_excludes_audience_clip_until_rules_ok_then_offers_it(world, loop):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD), ends_at=FAR_END)
    world.podcast("cr-clean", "Podcast Clean", brief=brief_of(), ends_at=FAR_END)
    a = world.clip("cr-aud", "a", 70.0)
    cands0, stats0 = loop.scan_clips(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE), mark=False)
    assert cands0 == [] and stats0["ready"] == 0, "FR2: unapproved audience clip does not fill the buffer"
    allow_rules(world.env.conn, "cr-aud")
    cands, stats = loop.scan_clips(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE), mark=False)
    assert len(cands) == 1 and stats["ready"] == 1
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (a,))
    world.env.conn.commit()
    world.clip("cr-clean", "a", 70.0)
    cands2, stats2 = loop.scan_clips(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE), mark=False)
    assert len(cands2) == 1 and stats2["ready"] == stats["ready"], "same counts as a campaign with no rule at all"


def test_1_7_scan_clips_does_not_offer_the_clip_of_a_follower_campaign_control(world, loop):
    world.podcast("cr-min", "Podcast Min", brief=brief_of(AUD, FOLLOWERS), ends_at=FAR_END)
    world.clip("cr-min", "a", 70.0)
    cands, stats = loop.scan_clips(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE), mark=False)
    assert cands == [] and stats["ready"] == 0


def test_1_7_pick_clip_skips_audience_clip_until_rules_ok_then_returns_it_not_follower(world, loop):
    world.podcast("cr-min", "Podcast Min", brief=brief_of(AUD, FOLLOWERS), ends_at=FAR_END, score=95.0)
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD), ends_at=FAR_END, score=30.0)
    world.clip("cr-min", "a", 99.0)
    world.clip("cr-aud", "a", 50.0)
    assert loop.pick_clip(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE)) is None
    allow_rules(world.env.conn, "cr-aud")
    picked = loop.pick_clip(world.env.conn, acct(world, "ig1"), NOW, None, set(ACTIVE))
    assert picked is not None
    chosen = picked[0] if isinstance(picked, tuple) else picked
    assert chosen is not None
    assert getattr(chosen, "campaign_id", None) == "cr-aud" or "cr-aud" in str(chosen), chosen


def test_1_7_the_post_stage_skips_audience_clip_until_rules_ok_then_would_post(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD), ends_at=FAR_END)
    only = world.clip("cr-aud", "a", 70.0)
    skipped = world.stage("ig1")
    assert skipped["action"] == "skip", skipped
    allow_rules(world.env.conn, "cr-aud")
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == only, res


# ================================================================================================================
# 5. the status report (2.1, 2.2)
# ================================================================================================================
CAMPAIGN_KEYS = {"id", "title", "source", "niche", "status", "platforms", "requires_sound", "ready", "posted", "posts",
                 "requirements", "blocked", "warnings", "min_views", "cpm", "max_payout", "rule_links",
                 "member_rules", "rejects",
                 "key", "paused", "paused_why", "closed", "gated_why", "market_id", "need", "url", "budget_total",
                 "budget_spent", "ends_at",  # AD6, AD12
                 "budget_read_at",  # AD23
                 "profit",  # AD29
                 "min_engagement_pct"}


def entry_of(st: dict, cid: str) -> dict:
    (e,) = [x for x in st["campaigns"] if x["id"] == cid]
    return e


def test_2_1_an_entry_has_exactly_the_documented_keys_including_warnings(world):
    world.podcast("cr-plain", "Podcast Plain")
    (e,) = world.tick()["campaigns"]
    assert set(e) == CAMPAIGN_KEYS, sorted(set(e) ^ CAMPAIGN_KEYS)
    assert isinstance(e["warnings"], str)


def test_2_1_a_campaign_without_any_rule_has_empty_warnings(world):
    world.podcast("cr-plain", "Podcast Plain", brief=brief_of())
    e = entry_of(world.tick(), "cr-plain")
    assert e["warnings"] == "" and e["blocked"] == ""


def test_2_1_an_audience_rule_in_the_brief_warns_and_blocks_until_rules_ok(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD))
    e = entry_of(world.tick(), "cr-aud")
    assert e["warnings"] == AUD_CODE
    assert e["blocked"] == UNFAIR_AUD
    allow_rules(world.env.conn, "cr-aud")
    e2 = entry_of(world.tick(), "cr-aud")
    assert e2["warnings"] == AUD_CODE
    assert e2["blocked"] == ""


def test_2_1_other_wordings_of_the_audience_rule_warn_and_block_until_rules_ok(world):
    for i, line in enumerate(AUD_OTHER):
        world.podcast(f"cr-{i}", f"Podcast {i}", brief=brief_of(line))
    got = {e["id"]: (e["warnings"], e["blocked"]) for e in world.tick()["campaigns"]}
    assert got == {"cr-0": (AUD_CODE, UNFAIR_AUD), "cr-1": (AUD_CODE, UNFAIR_AUD)}
    allow_rules(world.env.conn, "cr-0")
    got2 = {e["id"]: (e["warnings"], e["blocked"]) for e in world.tick()["campaigns"]}
    assert got2 == {"cr-0": (AUD_CODE, ""), "cr-1": (AUD_CODE, UNFAIR_AUD)}


def test_2_1_a_follower_minimum_next_to_the_audience_rule_blocks_and_warns(world):
    world.podcast("cr-both", "Podcast Both", brief=brief_of(FOLLOWERS, AUD))
    e = entry_of(world.tick(), "cr-both")
    assert e["blocked"] == "requirements: account_minimum"
    assert e["warnings"] == AUD_CODE


def test_2_1_a_blocking_rule_alone_has_no_warning(world):
    world.podcast("cr-min", "Podcast Min", brief=brief_of(FOLLOWERS))
    e = entry_of(world.tick(), "cr-min")
    assert e["blocked"] == "requirements: account_minimum" and e["warnings"] == ""


def test_2_1_the_blocked_text_never_names_the_audience_code(world):
    world.podcast("cr-many", "Podcast Many", brief=brief_of(SOUND, AUD, DEDICATED), kind="music")
    e = entry_of(world.tick(), "cr-many")
    assert e["blocked"] == "requirements: required_sound, music_campaign, dedicated_account"
    assert e["warnings"] == AUD_CODE


def test_2_1_an_audience_rule_only_on_a_linked_rule_page_warns_and_blocks_until_rules_ok(world):
    put_campaign(world, brief_of(f"Rules: {EMIRU}"), cid="cr-page")
    store_pages(world, "cr-page", **{EMIRU: page(text=RULES_TEXT + " " + AUD)})
    e = entry_of(world.tick(), "cr-page")
    assert e["warnings"] == AUD_CODE
    assert e["blocked"] == UNFAIR_AUD
    assert e["rule_links"] == [{"url": EMIRU, "status": "ok"}]
    allow_rules(world.env.conn, "cr-page")
    e2 = entry_of(world.tick(), "cr-page")
    assert e2["warnings"] == AUD_CODE
    assert e2["blocked"] == ""


def test_2_1_the_rule_page_is_not_read_by_the_tick_so_an_unread_page_gives_no_warning(world, guards):
    put_campaign(world, brief_of(f"Rules: {EMIRU}"), cid="cr-page")
    e = entry_of(world.tick(), "cr-page")
    assert e["warnings"] == ""
    assert e["blocked"] == f"rules link not read: {EMIRU}"
    assert guards.net == []


def test_2_1_an_audience_rule_only_in_the_member_text_warns_and_blocks_until_rules_ok(world):
    world.podcast("cr-mem", "Podcast Mem", status="joined", brief=brief_of(), ends_at=FAR_END)
    mr().store(world.env.conn, "cr-mem", MEMBER_CLEAN + " " + AUD, NOW)
    e = entry_of(world.tick(), "cr-mem")
    assert e["warnings"] == AUD_CODE
    assert e["blocked"] == UNFAIR_AUD
    allow_rules(world.env.conn, "cr-mem")
    e2 = entry_of(world.tick(), "cr-mem")
    assert e2["warnings"] == AUD_CODE
    assert e2["blocked"] == ""


def test_2_1_a_joined_campaign_whose_member_page_was_not_read_is_blocked_for_unfair_rules_then_member_rules(world):
    world.podcast("cr-mem", "Podcast Mem", status="joined", brief=brief_of(AUD), ends_at=FAR_END)
    e = entry_of(world.tick(), "cr-mem")
    assert e["blocked"] == UNFAIR_AUD
    assert e["warnings"] == AUD_CODE, "the brief itself has the rule, the block does not hide the warning"
    allow_rules(world.env.conn, "cr-mem")
    e2 = entry_of(world.tick(), "cr-mem")
    assert e2["blocked"] == "member rules not read"
    assert e2["warnings"] == AUD_CODE


def test_2_1_brief_page_and_member_text_each_contribute_and_the_warning_is_listed_once(world):
    put_campaign(world, brief_of(AUD, f"Rules: {EMIRU}"), cid="cr-all", status="joined")
    store_pages(world, "cr-all", **{EMIRU: page(text=RULES_TEXT + " " + AUD)})
    mr().store(world.env.conn, "cr-all", MEMBER_CLEAN + " " + AUD, NOW)
    e = entry_of(world.tick(), "cr-all")
    assert e["warnings"] == AUD_CODE
    assert e["blocked"] == UNFAIR_AUD
    allow_rules(world.env.conn, "cr-all")
    e2 = entry_of(world.tick(), "cr-all")
    assert e2["warnings"] == AUD_CODE
    assert e2["blocked"] == ""


def test_2_1_each_campaign_has_its_own_warnings(world):
    world.podcast("cr-a", "Alpha Podcast", brief=brief_of(AUD))
    world.podcast("cr-b", "Bravo Podcast", brief=brief_of())
    world.podcast("cr-c", "Charlie Podcast", brief=brief_of(AUD, FOLLOWERS))
    got = {e["id"]: (e["warnings"], e["blocked"]) for e in world.tick()["campaigns"]}
    assert got == {"cr-a": (AUD_CODE, UNFAIR_AUD), "cr-b": ("", ""), "cr-c": (AUD_CODE, "requirements: account_minimum")}
    allow_rules(world.env.conn, "cr-a")
    allow_rules(world.env.conn, "cr-c")
    got_ok = {e["id"]: (e["warnings"], e["blocked"]) for e in world.tick()["campaigns"]}
    assert got_ok == {"cr-a": (AUD_CODE, ""), "cr-b": ("", ""), "cr-c": (AUD_CODE, "requirements: account_minimum")}


def test_2_1_warnings_is_written_to_the_status_file(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD))
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert [e["warnings"] for e in on_disk["campaigns"]] == [AUD_CODE]


def test_2_1_a_tick_changes_nothing_for_an_audience_campaign(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD))
    world.clip("cr-aud", "a", 80.0)
    before = world.snapshot()
    world.tick()
    world.tick()
    assert world.snapshot() == before


def test_2_1_the_post_plan_skips_audience_campaign_until_rules_ok_then_names_its_clip(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD))
    only = world.clip("cr-aud", "a", 80.0)
    skipped = plan_of(world.tick())["ig1"]
    assert skipped["action"] == "skip", skipped
    allow_rules(world.env.conn, "cr-aud")
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(only) and e["campaign"] == "Podcast Aud"


def entries_for_format(*extra: dict) -> list[dict]:
    base = {"id": "c1", "title": "Podcast Alpha", "niche": "", "status": "picked", "platforms": ["instagram"],
            "requires_sound": False, "ready": 3, "posted": 2, "posts": 5, "requirements": "", "blocked": ""}
    return [dict(base, **e) for e in extra]


def test_2_2_a_warning_is_appended_to_the_campaign_line(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=entries_for_format(
        {"warnings": AUD_CODE}))
    out = lines_of(fmt(st))
    assert f"  Podcast Alpha [picked] ready 3, posted 2, warning: {AUD_CODE}" in out, out


def test_2_2_the_warning_follows_the_blocked_part(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=entries_for_format(
        {"id": "c2", "title": "Podcast Beta", "status": "joined", "blocked": "requirements: account_minimum",
         "warnings": AUD_CODE}))
    out = lines_of(fmt(st))
    assert (f"  Podcast Beta [joined] ready 3, posted 2, blocked: requirements: account_minimum, "
            f"warning: {AUD_CODE}") in out, out


def test_2_2_the_warning_follows_requires_sound_and_blocked(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=entries_for_format(
        {"id": "c3", "title": "Podcast Gamma", "status": "joined", "requires_sound": True,
         "blocked": "required sound", "warnings": AUD_CODE}))
    out = lines_of(fmt(st))
    assert f"  Podcast Gamma [joined] ready 3, posted 2, requires sound, blocked: required sound, warning: {AUD_CODE}" in out


def test_2_2_several_warning_codes_are_shown_as_given(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=entries_for_format(
        {"warnings": "audience_requirement, other_code"}))
    out = lines_of(fmt(st))
    assert "  Podcast Alpha [picked] ready 3, posted 2, warning: audience_requirement, other_code" in out, out


@pytest.mark.parametrize("extra", [{}, {"warnings": ""}])
def test_2_2_without_warnings_the_line_is_exactly_as_before(world, extra):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=entries_for_format(
        dict(extra), dict(extra, id="c2", title="Podcast Beta", status="joined", blocked="required sound")))
    out = lines_of(fmt(st))
    assert "  Podcast Alpha [picked] ready 3, posted 2" in out
    assert "  Podcast Beta [joined] ready 3, posted 2, blocked: required sound" in out
    assert not any("warning" in ln for ln in out)


def test_2_2_the_line_of_a_real_tick_shows_the_block_and_warning(world):
    world.podcast("cr-aud", "Podcast Aud", brief=brief_of(AUD))
    world.clip("cr-aud", "a", 80.0)
    world.podcast("cr-plain", "Podcast Plain", brief=brief_of())
    world.podcast("cr-both", "Podcast Both", brief=brief_of(FOLLOWERS, AUD))
    out = lines_of(fmt(world.tick()))
    assert (f"  Podcast Aud [picked] (contentrewards) ready 1, posted 0, blocked: {UNFAIR_AUD}, "
            f"warning: {AUD_CODE}") in out, out
    assert "  Podcast Plain [picked] (contentrewards) ready 0, posted 0" in out
    assert (f"  Podcast Both [picked] (contentrewards) ready 0, posted 0, blocked: requirements: account_minimum, "
            f"warning: {AUD_CODE}") in out
    assert not any(ln.startswith("  Podcast Plain") and "warning" in ln for ln in out)
    allow_rules(world.env.conn, "cr-aud")
    out2 = lines_of(fmt(world.tick()))
    assert f"  Podcast Aud [picked] (contentrewards) ready 1, posted 0, warning: {AUD_CODE}" in out2, out2


# ================================================================================================================
# 6. the daily join limit (3.1, 3.2)
# ================================================================================================================
@pytest.fixture
def jenv(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=30)
    return e


def joins_allowed(env, loop, now, used: int) -> bool:
    seed_joins(env, now, used)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    return job is not None and job[0] == "join"


def test_3_1_the_default_allows_ten_joins_a_day(jenv, loop, now):
    add_campaign(jenv, "cr-b", 80)
    assert joins_allowed(jenv, loop, now, 0)
    for used in (3, 4, 5, 9):
        assert joins_allowed(jenv, loop, now, used), f"join number {used + 1} is allowed by the default"


def test_3_1_the_tenth_join_is_the_last_one(jenv, loop, now):
    add_campaign(jenv, "cr-b", 80)
    assert not joins_allowed(jenv, loop, now, 10)
    assert not joins_allowed(jenv, loop, now, 11)


def test_3_1_a_spent_budget_still_fetches_and_clips_for_joined_campaigns(jenv, loop, now):
    add_joined(jenv, "cr-a", 90)
    add_campaign(jenv, "cr-b", 80)
    seed_joins(jenv, now, 10)
    job = loop.pick_heavy_job(jenv.conn, jenv.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-a"
    add_sources(jenv, "cr-a", 1)
    job = loop.pick_heavy_job(jenv.conn, jenv.cfg, now)
    assert job is not None and job[0] == "clip"


@pytest.mark.parametrize("cap", [1, 2, 3, 5, 20])
def test_3_1_a_value_in_the_settings_still_overrides_the_default(jenv, loop, now, cap):
    use_settings(jenv, top_n_campaigns=30, max_joins_per_day=cap)
    add_campaign(jenv, "cr-b", 80)
    assert joins_allowed(jenv, loop, now, cap - 1), f"join number {cap} is allowed with a cap of {cap}"
    assert not joins_allowed(jenv, loop, now, cap), f"join number {cap + 1} is not"


def test_3_1_a_higher_value_than_ten_allows_more(jenv, loop, now):
    use_settings(jenv, top_n_campaigns=30, max_joins_per_day=15)
    add_campaign(jenv, "cr-b", 80)
    assert joins_allowed(jenv, loop, now, 10)
    assert joins_allowed(jenv, loop, now, 14)
    assert not joins_allowed(jenv, loop, now, 15)


@pytest.mark.parametrize("junk", ["many", "", None, [3], "ten"], ids=["word", "empty", "null", "list", "ten"])
def test_3_1_a_value_that_is_not_a_number_falls_back_to_ten(jenv, loop, now, junk):
    use_settings(jenv, top_n_campaigns=30, max_joins_per_day=junk)
    add_campaign(jenv, "cr-b", 80)
    assert joins_allowed(jenv, loop, now, 9), f"{junk!r}: nine joins used, the tenth is allowed"
    assert not joins_allowed(jenv, loop, now, 10), f"{junk!r}: ten joins used, no more"


def test_3_1_yesterdays_joins_do_not_use_todays_budget(jenv, loop, now):
    add_campaign(jenv, "cr-b", 80)
    kv_set(jenv, f"joins:{(now - timedelta(days=1)).date().isoformat()}", 10)
    job = loop.pick_heavy_job(jenv.conn, jenv.cfg, now)
    assert job is not None and job[0] == "join"


def ranked(env, n: int) -> list[str]:
    ids = [f"cr-{i:02d}" for i in range(n)]
    for i, cid in enumerate(ids):
        add_campaign(env, cid, 95 - 3 * i)
    return ids


def test_3_1_a_whole_day_of_dead_joins_stops_at_ten_campaigns(jenv, loop, monkeypatch, tmp_path, now):
    ids = ranked(jenv, 13)
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, jenv, tmp_path, per_campaign=1)
    install_clip(monkeypatch, default="nospeech")
    drive(jenv, loop, now, max_steps=200)
    assert joins["ids"] == ids[:10], f"the best ten campaigns are joined, in order: {joins['ids']}"
    assert jenv.rows("SELECT value FROM kv WHERE key LIKE 'joins:%'") == [("10",)] or \
        [int(r[0]) for r in jenv.rows("SELECT value FROM kv WHERE key LIKE 'joins:%'")] == [10]
    assert jenv.rows("SELECT status FROM campaigns WHERE id=?", (ids[10],))[0][0] == "open"


def test_3_1_an_audience_campaign_does_not_hold_back_other_joins_and_uses_the_tenth_slot_after_rules_ok(jenv, loop, monkeypatch, tmp_path, now):
    """Two campaigns with an audience rule have the best scores, nine have no such rule. Without rules_ok only the
    nine clean campaigns are joined (FR2); once rules_ok is set on both audience campaigns, the better one takes the
    tenth join and nothing is left for the other (FR4)."""
    ids = ranked(jenv, 11)
    for cid in ids[:2]:
        payload = json.loads(jenv.rows("SELECT json FROM campaigns WHERE id=?", (cid,))[0][0])
        payload["brief_text"] = brief_of(AUD)
        jenv.conn.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps(payload), cid))
    jenv.conn.commit()
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, jenv, tmp_path, per_campaign=1)
    install_clip(monkeypatch, default="nospeech")
    drive(jenv, loop, now, max_steps=200)
    assert joins["ids"] == ids[2:], "FR2: unapproved audience campaigns are not joined and do not block clean joins"
    assert jenv.rows("SELECT status FROM campaigns WHERE id=?", (ids[0],))[0][0] == "open"
    assert jenv.rows("SELECT status FROM campaigns WHERE id=?", (ids[1],))[0][0] == "open"
    for cid in ids[:2]:
        allow_rules(jenv.conn, cid)
    drive(jenv, loop, now, max_steps=200)
    assert joins["ids"] == [*ids[2:], ids[0]], "FR4: approved audience campaign takes the 10th join slot"
    assert jenv.rows("SELECT status FROM campaigns WHERE id=?", (ids[1],))[0][0] == "open"


def test_3_2_a_pending_joined_campaign_still_holds_back_new_joins_below_the_limit(jenv, loop, now):
    add_joined(jenv, "cr-a", 90)
    add_campaign(jenv, "cr-b", 80)
    assert loop.pending_joined(jenv.conn) == ["cr-a"], "setup: joined with no footage is pending"
    seed_joins(jenv, now, 1)
    job = loop.pick_heavy_job(jenv.conn, jenv.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-a", "no new join while one is pending"


def test_3_2_a_joined_campaign_with_footage_left_to_clip_holds_the_next_join(jenv, loop, now):
    add_joined(jenv, "cr-a", 90)
    add_sources(jenv, "cr-a", 2)
    add_campaign(jenv, "cr-b", 80)
    job = loop.pick_heavy_job(jenv.conn, jenv.cfg, now)
    assert job is not None and job[0] == "clip", "footage is clipped before another campaign is joined"


def test_3_2_only_a_fresh_join_spends_budget(jenv, loop, monkeypatch, now):
    add_campaign(jenv, "cr-a", 90)
    install_join(monkeypatch, {"cr-a": "already_joined"})
    loop.join_stage(jenv.conn, jenv.cfg, "cr-a")
    assert jenv.rows("SELECT key FROM kv WHERE key LIKE 'joins:%'") == [] or \
        [int(r[0]) for r in jenv.rows("SELECT value FROM kv WHERE key LIKE 'joins:%'")] == [0]


def test_cr12_audience_rule_next_to_follower_minimum_warns_only_and_filters_accounts(env, loop, now, req):
    """CR12: a follower minimum next to an audience rule does not block the campaign; it filters per account."""
    from autoclip import compliance, db

    brief = brief_of("Minimum 1,000 followers.", AUD)
    put_brief(env, "cr-aud-foll", brief)
    c = db.get_campaign(env.conn, "cr-aud-foll")
    assert req.unmet(c) == [AUD_CODE]
    assert req.blocking(c) == []
    assert req.warnings(c) == [AUD_CODE]
    assert req.follower_floor(c.brief_text) == 1000
    assert blk(env, loop, "cr-aud-foll", now) == UNFAIR_AUD
    allow_rules(env.conn, "cr-aud-foll")
    assert blk(env, loop, "cr-aud-foll", now) is None
    acct = env.cfg.accounts[0]
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(c, acct, follower_count=999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=1000)
    )
