"""PAC1 to PAC3: the two command surfaces, saved identity, and intake decisions."""
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from hashlib import sha256
import json
from tempfile import TemporaryDirectory

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, cli

USES_MEMBER_RULES = True
SCRIPTS_CAMPAIGN_STATUS = True

URL = "https://promote.fun/campaigns/studio"
TITLE = "Studio Craft Podcast"
RULES = "Clip a memorable moment from the studio interview and add readable captions."
WATCH = "https://www.youtube.com/watch?v=AbCdef12345"
SLUGS = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=14)


def add_args(*, source="promotefun", url=URL, title=TITLE, platforms=("instagram",),
             rules=RULES, cpm="5.50", extra=()):
    args = ["campaign-add", "--source", source, "--url", url, "--title", title,
            "--platforms", *platforms]
    if rules is not None:
        args.extend(["--rules", rules])
    if cpm is not None:
        args.extend(["--cpm", cpm])
    return [*args, *extra]


def app(env, *args):
    return appbridge.dispatch(env.cfg, list(args))


def campaign_id(source, canonical):
    return f"{source}-{sha256(canonical.encode('utf-8')).hexdigest()[:24]}"


def saved(env, cid):
    rows = env.rows("SELECT json FROM campaigns WHERE id=?", (cid,))
    assert len(rows) == 1, rows
    return json.loads(rows[0][0])


def refused(result, code="refused"):
    assert result == {"ok": False, "code": code, "error": result.get("error")}
    assert result["error"] and isinstance(result["error"], str), result
    return result["error"]


@pytest.fixture(autouse=True)
def pasted_campaign_test_home(tmp_path, monkeypatch):
    fake_home = tmp_path / "user"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(fake_home / "publikclip"))
    monkeypatch.setenv("AUTOCLIP_NO_SYNC", "1")
    monkeypatch.delenv("AUTOCLIP_DATA", raising=False)
    monkeypatch.delenv("PUBLIKCLIP_WORKTREE", raising=False)


@contextmanager
def isolated(make_env, tmp_path, accounts=None):
    # A separate SQLite database for each generated example, including shrink retries.
    with TemporaryDirectory(dir=tmp_path) as home:
        env = make_env(accounts, home_name=home)
        try:
            yield env
        finally:
            env.conn.close()


@pytest.mark.parametrize("flag,value", [
    ("--cpm", "0"), ("--cpm", "nan"), ("--cap-per-post", "inf"),
    ("--cap-per-post", "-9"), ("--budget-left", "-0.01"),
    ("--budget-left", "nan"), ("--min-views", "-1"),
    ("--end-date", "2099-08-12T18:31:00"),
])
def test_PAC1_invalid_terms_leave_database_empty(make_env, flag, value):
    env = make_env()
    refused(app(env, *add_args(cpm=None if flag == "--cpm" else "5.50",
                              extra=(flag, value))))
    assert env.rows("SELECT id FROM campaigns") == []


def test_PAC1_PAC3_cli_and_bridge_exit_codes(make_env, capsys):
    env = make_env()
    assert cli.main(add_args()) == 0
    bad_link = add_args(url="https://tryshoot.com/campaigns/wrong-market")
    assert cli.main(bad_link) == 1
    capsys.readouterr()
    assert cli.main(["app", *bad_link]) == 0
    refused(json.loads(capsys.readouterr().out))
    incomplete = ["campaign-add", "--source", "promotefun"]
    assert cli.main(["app", *incomplete]) == 0
    refused(json.loads(capsys.readouterr().out), "bad_args")
    with pytest.raises(SystemExit) as caught:
        cli.main(incomplete)
    assert caught.value.code == 2
    assert env.rows("SELECT id FROM campaigns") == [(campaign_id("promotefun", URL),)]


@seed(12101)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(platforms=st.lists(st.sampled_from(["youtube", "instagram", "tiktok"]),
                          min_size=1, max_size=8),
       units=st.integers(1, 50_000), day=st.dates(date(2099, 1, 1), date(2100, 12, 31)))
def test_property_PAC1_normalizes_platforms_and_preserves_typed_terms(make_env, tmp_path,
                                                                      platforms, units, day):
    with isolated(make_env, tmp_path) as env:
        rate = units / 100
        terms = ("--min-views", str(units), "--cap-per-post", str(rate),
                 "--budget-left", "17.25", "--end-date", day.isoformat())
        spellings = (",".join(p.upper() for p in platforms[:2]), *platforms[2:])
        result = app(env, *add_args(source=" Try Shoot! ", url="https://tryshoot.com/campaigns/studio",
                                    title=f" {TITLE} ", platforms=spellings, cpm=str(rate), extra=terms))
        assert result["ok"] is True, result
        data = saved(env, campaign_id("tryshoot", "https://tryshoot.com/campaigns/studio"))
        assert data["title"] == TITLE
        assert data["platforms"] == list(dict.fromkeys(platforms))
        assert data["cpm_by_platform"] == dict.fromkeys(platforms, rate)
        assert data["min_views"] == units
        assert data["max_payout_per_clip"] == rate
        expires = datetime.fromisoformat(data["ends_at"])
        assert datetime.combine(day, time(23, 59, 59), timezone.utc) <= expires
        assert expires.date() == day


@pytest.mark.parametrize("url", [
    "http://promote.fun/campaigns/studio", "https://tryshoot.com/campaigns/studio",
    "https://promote.fun.example/campaigns/studio", "https://user@promote.fun/campaigns/studio",
    "https://promote.fun:443/campaigns/studio", "https://promote.fun/",
    "https://promote.fun/cam paigns/studio", "https://promote.fun/cam\tpaigns/studio",
    "https://promote.fun/campaigns\\studio",
])
def test_PAC2_refuses_bad_marketplace_url(make_env, url):
    env = make_env()
    refused(app(env, *add_args(url=url)))
    assert env.rows("SELECT id FROM campaigns") == []


@seed(12102)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(slug=SLUGS, token=SLUGS, try_shoot=st.booleans())
def test_property_PAC2_identity_and_replacement(make_env, tmp_path, slug, token, try_shoot):
    source, domain = ("tryshoot", "tryshoot.com") if try_shoot else ("promotefun", "promote.fun")
    canonical = f"https://{domain}/campaigns/{slug}?b={token}&a=2"
    variant = f"https://WWW.{domain.upper()}/campaigns/{slug}/?b={token}&a=2#overview"
    cid = campaign_id(source, canonical)
    with isolated(make_env, tmp_path) as env:
        first = app(env, *add_args(source=source, url=variant, extra=("--min-views", "3000")))
        assert first == {"ok": True, "id": cid, "status": "added", "reason": None, "updated": False}
        assert saved(env, cid)["url"] == canonical
        assert app(env, "campaign-joined", "--id", cid)["ok"] is True
        changed = app(env, *add_args(source=source, url=canonical, title="Studio Craft Season Two",
                                     rules="Find a practical audio tip and explain it in captions.",
                                     platforms=("youtube",), cpm="7.25"))
        assert changed == {"ok": True, "id": cid, "status": "added", "reason": None, "updated": True}
        assert env.rows("SELECT id, status FROM campaigns") == [(cid, "joined")]
        data = saved(env, cid)
        assert data["title"] == "Studio Craft Season Two"
        assert data["brief_text"] == "Find a practical audio tip and explain it in captions."
        assert data["platforms"] == ["youtube"]
        assert data["cpm_by_platform"] == {"youtube": 7.25}
        assert data.get("min_views") is None
        assert data.get("ends_at") is None


@pytest.mark.parametrize("rules,cpm,needle", [
    (None, "5.50", "rule"), ("   Short caption.  ", "5.50", "rule"),
    (RULES, None, "pay"),
    ("Minimum 12,345 followers required on Instagram to take part.", "5.50", "12345"),
])
def test_PAC3_incomplete_or_ineligible_intake_is_saved_but_held(make_env, rules, cpm, needle):
    env = make_env()
    result = app(env, *add_args(rules=rules, cpm=cpm))
    cid = campaign_id("promotefun", URL)
    assert result == {"ok": True, "id": cid, "status": "held", "reason": result.get("reason"),
                      "updated": False}
    assert needle in result["reason"].lower().replace(",", ""), result
    assert saved(env, cid)["url"] == URL
    if cpm is None:
        assert not saved(env, cid)["cpm_by_platform"]
    refused(app(env, "campaign-joined", "--id", cid), "cannot_join")


def test_PAC3_gambling_refusal_keeps_the_previous_campaign(make_env):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    assert app(env, *add_args())["status"] == "added"
    before = saved(env, cid)
    result = app(env, *add_args(title="Online Casino Gambling and Sports Betting",
                               rules="Promote casino gambling and encourage viewers to place sports bets."))
    refused(result)
    assert saved(env, cid) == before


@seed(12103)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(slug=SLUGS, paid=st.booleans(), enough_rules=st.booleans())
def test_property_PAC3_hold_exactly_when_rules_or_rate_missing(make_env, tmp_path,
                                                              slug, paid, enough_rules):
    url = f"https://promote.fun/campaigns/{slug}"
    expected_hold = not (paid and enough_rules)
    with isolated(make_env, tmp_path) as env:
        result = app(env, *add_args(url=url, cpm="8" if paid else None,
                                    rules=RULES if enough_rules else "Clip it."))
        cid = campaign_id("promotefun", url)
        assert result == {"ok": True, "id": cid, "status": "held" if expected_hold else "added",
                          "reason": result.get("reason"), "updated": False}
        if expected_hold:
            assert isinstance(result["reason"], str) and result["reason"].strip(), result
        else:
            assert result["reason"] is None
        assert env.rows("SELECT id FROM campaigns") == [(cid,)]


@pytest.mark.parametrize("edited", ["title", "rules"])
def test_PAC2_owner_acceptance_is_cleared_when_accepted_text_changes(make_env, edited):
    env = make_env()
    cid = campaign_id("promotefun", URL)
    unfair = f"{RULES} On Instagram the minimum engagement rate is 1%."
    initial = app(env, *add_args(rules=unfair))
    assert initial["status"] == "held" and "unfair" in initial["reason"].lower(), initial
    assert app(env, "campaign-set", "--id", cid, "--action", "work")["ok"] is True
    assert app(env, "campaign-joined", "--id", cid)["status"] == "joined"

    updated = app(env, *add_args(
        title="Studio Craft Season Two" if edited == "title" else TITLE,
        rules=f"{unfair} Crop to portrait." if edited == "rules" else unfair))
    assert (updated["ok"], updated["status"], updated["updated"]) == (True, "held", True)
    assert "unfair" in updated["reason"].lower()
    assert env.rows("SELECT status FROM campaigns WHERE id=?", (cid,)) == [("joined",)]


@pytest.mark.parametrize("option", [
    ("--source", "clipster"), ("--title", "   "), ("--url", "   "),
    ("--platforms", "instagram,facebook"), ("--platforms", ","),
])
def test_PAC1_rejects_missing_or_unsupported_required_values(make_env, option):
    env = make_env()
    flag, value = option
    args = add_args()
    args[args.index(flag) + 1] = value
    refused(app(env, *args))
    assert env.rows("SELECT id FROM campaigns") == []
