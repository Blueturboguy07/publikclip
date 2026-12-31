"""PAC4 and PAC5: owner-supplied rules, footage, and campaign lifetime."""
from datetime import datetime, timedelta, timezone

import sys
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import cli, db, loop, memberrules, profit
from conftest import make_campaign
from loopclock import FakeClock
from test_pasted_campaign_intake import (
    RULES, SLUGS, URL, WATCH, add_args, app, campaign_id, isolated, pasted_campaign_test_home, refused, saved,
)
from test_profit_hooks import _insert_score
from test_scout_unseen_not_live import FakeSource, run_scout

USES_MEMBER_RULES = True
SCRIPTS_CAMPAIGN_STATUS = True
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
DOC = "https://docs.google.com/document/d/StudioRules/edit"


@pytest.fixture
def public_footage_metadata(monkeypatch):
    class YoutubeDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, url, *, download):
            assert url in (WATCH, "https://youtu.be/AbCdef12345")
            assert download is False
            return {"id": "AbCdef12345", "title": "Studio interview", "duration": 120,
                    "extractor_key": "Youtube"}

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=YoutubeDL))


def document(url, text):
    return ("--rule-document", url, text)


@seed(12104)
@settings(max_examples=10, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(suffix=SLUGS, from_footage=st.booleans())
def test_property_PAC4_document_closure_requires_transitive_text_once(
    make_env, tmp_path, guards, browser, suffix, from_footage
):
    second = f"https://docs.google.com/document/d/StudioNotes{suffix}/edit"
    rules = RULES if from_footage else f"{RULES} Read the rules at {DOC}"
    footage = ("--footage", DOC) if from_footage else ()
    first_text = document(DOC, f"Use on-screen captions. More details: {second}")
    with isolated(make_env, tmp_path) as env:
        initial = app(env, *add_args(rules=rules, extra=footage))
        assert initial["status"] == "held" and DOC in initial["reason"], initial
        partial = app(env, *add_args(rules=rules, extra=(*footage, *first_text)))
        assert partial["status"] == "held" and second in partial["reason"], partial
        complete = app(env, *add_args(
            rules=rules, extra=(*footage, *first_text,
                                *document(second, f"Keep the intro short. Back to the main rules: {DOC}"))))
        assert complete == {"ok": True, "id": campaign_id("promotefun", URL), "status": "added",
                            "reason": None, "updated": True}
        assert not guards.net
        assert not browser.touched


@pytest.mark.parametrize("bad_doc", ["", "Sign in to continue to Google Docs", "word " * 60_000])
def test_PAC4_refused_document_preserves_previously_pasted_rules(make_env, bad_doc):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    rules = f"{RULES} Read {DOC}"
    safe_doc = document(DOC, "Include the host's explanation in the clip.")
    assert app(env, *add_args(rules=rules, extra=safe_doc))["status"] == "added"
    refused(app(env, *add_args(rules=rules, title="Changed Studio Title",
                               extra=document(DOC, bad_doc))))
    assert saved(env, cid)["title"] == "Studio Craft Podcast"
    assert app(env, "campaign-joined", "--id", cid)["ok"] is True


def test_PAC4_unreferenced_and_prohibited_linked_documents_are_refused(make_env, guards):
    env = make_env()
    refused(app(env, *add_args(extra=document(DOC, RULES))))
    refused(app(env, *add_args(rules=f"{RULES} Read {DOC}", extra=document(
        DOC, "Promote casino gambling, online slots, and sports betting deposits."))))
    assert env.rows("SELECT id FROM campaigns") == []
    assert not guards.net


def test_PAC4_marketplace_footage_holds_until_replaced_by_supported_source(make_env, guards, public_footage_metadata):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    result = app(env, *add_args(extra=("--footage", URL)))
    assert result["status"] == "held" and result["reason"], result
    assert saved(env, cid)["source_footage_urls"] == []
    result = app(env, *add_args(extra=("--footage", "https://youtu.be/AbCdef12345")))
    assert result["status"] == "added", result
    assert saved(env, cid)["source_footage_urls"] == [WATCH]
    assert not guards.net


@seed(12105)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(balance=st.one_of(st.none(), st.integers(0, 200)),
       seconds=st.one_of(st.none(), st.integers(-3, 3)),
       scans=st.integers(3, 7))
def test_property_PAC5_end_boundary_and_scan_absence(
    make_env, tmp_path, monkeypatch, balance, seconds, scans
):
    with monkeypatch.context() as clock_patch, isolated(make_env, tmp_path) as env:
        FakeClock(NOW).install(clock_patch)
        args = []
        if balance is not None:
            args.extend(["--budget-left", str(balance)])
        if seconds is not None:
            args.extend(["--end-date", (NOW + timedelta(seconds=seconds)).isoformat()])
        ended = balance == 0 or (seconds is not None and seconds <= 0)
        cid = campaign_id("promotefun", URL)
        result = app(env, *add_args(extra=args))
        assert result["status"] == ("held" if ended else "added"), result
        for _ in range(scans):
            run_scout(env, FakeSource("contentrewards"), FakeSource("promotefun"), now=NOW)
        assert db.kv_get(env.conn, f"unseen:{cid}") in (None, "0")
        joined = app(env, "campaign-joined", "--id", cid)
        if ended:
            refused(joined, "cannot_join")
        else:
            assert joined["status"] == "joined", joined
        if balance is None:
            data = saved(env, cid)
            assert data.get("budget_total") is None and data.get("budget_spent") is None


def test_PAC2_PAC5_explicit_end_is_idempotent_and_cannot_be_undone(make_env, capsys):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    assert app(env, *add_args())["status"] == "added"
    assert app(env, "campaign-joined", "--id", cid)["status"] == "joined"
    assert cli.main(["campaign-end", "--id", cid]) == 0
    capsys.readouterr()
    assert app(env, "campaign-end", "--id", cid) == {"ok": True, "id": cid, "status": "ended"}
    refused(app(env, *add_args(title="Attempt to restart the ended campaign")))
    refused(app(env, "campaign-joined", "--id", cid), "cannot_join")
    refused(app(env, "campaign-end", "--id", "missing-local-campaign"))
    assert saved(env, cid)["title"] == "Studio Craft Podcast"


def test_PAC5_positive_owner_balance_revives_only_an_implicitly_ended_campaign(make_env):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    initial = app(env, *add_args(extra=("--budget-left", "0")))
    assert initial["status"] == "held"
    refused(app(env, "campaign-joined", "--id", cid), "cannot_join")
    replenish = app(env, *add_args(extra=("--budget-left", "12.75")))
    assert replenish == {"ok": True, "id": cid, "status": "added", "reason": None, "updated": True}
    assert app(env, "campaign-joined", "--id", cid)["status"] == "joined"


def test_PAC5_profit_order_includes_pasted_and_ordinary_campaigns(make_env, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    env = make_env()
    cid = campaign_id("promotefun", URL)
    other = make_campaign(
        id="ordinary-podcast", title="Ordinary Studio Podcast", source="contentrewards",
        ends_at="2026-12-22T00:00:00+00:00", score=100.0, brief_text=RULES,
    )
    db.save_campaign(env.conn, other, status="joined")
    memberrules.store(env.conn, other.id, RULES, NOW)
    assert app(env, *add_args(extra=("--min-views", "1500", "--cap-per-post", "1.25",
                                    "--budget-left", "40", "--end-date", "2026-12-22")))["status"] == "added"
    assert app(env, "campaign-joined", "--id", cid)["status"] == "joined"
    refreshed = profit.update(env.conn, env.cfg, NOW)
    assert refreshed["active"], refreshed
    by_id = {r["campaign_id"]: r for r in profit.scores(env.conn, env.cfg, NOW)}
    assert by_id[cid]["need"] == 1500
    assert 0 < by_id[cid]["usd"] <= 1.25

    scout_scores = dict(env.rows("SELECT id, score FROM campaigns"))
    assert scout_scores[other.id] > scout_scores[cid]
    # Provide known fitted scores to isolate work ordering from the statistical fit.
    # The lower ordinary score must follow the pasted campaign despite its scout score.
    _insert_score(env.conn, cid, usd=9, value=9, updated_at=NOW, platform="instagram", account_id="ig1")
    _insert_score(env.conn, other.id, usd=3, value=3, updated_at=NOW, platform="instagram", account_id="ig1")
    order = [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW, no_account_filter=True)]
    assert order == [cid, other.id]
    assert app(env, "campaign-end", "--id", cid)["status"] == "ended"
    order = [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW, no_account_filter=True)]
    assert order == [other.id]
