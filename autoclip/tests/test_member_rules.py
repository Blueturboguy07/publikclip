"""Read the rules a Content Rewards campaign shows only to members, and act on them (spec-member.md, Parts 1.3, 1.4, 2, 3).

Written from the spec and the public contract only: autoclip.memberrules (store, stored, text, needed),
autoclip.submit.contentrewards (JoinResult.member_text, MemberPage, read_member_page, join_campaign),
autoclip.loop (join_stage, heavy_job, refresh_member_rules, campaign_block, pick_heavy_job, post_stage, run),
autoclip.remote.tick and the kv key `memberrules:<campaign id>`. Nothing here reads the implementation.

The browser functions (spec 1.1 and 1.2) are tested only through injected fakes at the loop level: the join stub
returns a JoinResult-like object carrying `member_text`, and the reader of the backfill is a fake
`read_member_page(cfg, campaign_url) -> object with status and text`. Apart from the dataclass defaults and the
three early exits of read_member_page that never touch a page (PAUSE file, profile lock, marketplace stop), no test
here drives a page.

Groups:
  1. JoinResult.member_text, MemberPage and the early exits of read_member_page (no page is opened)
  2. memberrules.store / stored / text / needed, both sides of every condition
  3. the join step stores member_text (1.4)
  4. loop.refresh_member_rules: order, limit, stops, the hourly retry, never raises
  5. loop.campaign_block: outcomes and precedence
  6. a real loop pass: not fetched, clipped or posted until read, then worked; the code of the live case
  7. the main loop: once per pass before heavy work, not under PAUSE, not while the marketplace key is stopped
  8. the notice and the warn event, once
  9. the remote status: `member_rules`, and no reader call from the tick or the post plan

Assumptions where the spec is open (marked ASSUMPTION where used):
  * `at` of a stored entry is an ISO timestamp string equal to the `now` given to `store`;
  * a later `store` for the same campaign replaces the earlier entry;
  * "most posts" counts the campaign's published posts; ties are broken by title, ascending;
  * "limit" caps the number of campaigns the reader is called for, and the pass is judged on campaigns that answer ok;
  * the hourly retry is measured from the last attempt: an attempt 59 minutes after the previous one is refused, one
    61 minutes after it is allowed;
  * a campaign that is not joined (picked, open, ...) with member text stored is shown as "read" in the status, one
    that is not joined and has nothing stored is shown as "n/a" (only the joined ones are tested for "read").
"""
from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import iso, make_campaign
from loopkit import (_patch_everywhere, install_post_spy, loop_accounts, neutralize_stages, pick_campaign,  # noqa: F401
                     run_loop_once, utcnow)  # utcnow: importing it installs the fixed midday clock (see conftest)
from test_join_gate_nospeech import add_sources, install_clip, install_fetch, use_settings
from test_remote_visibility import NOW, errors_of, world  # noqa: F401  (world is a pytest fixture)
from test_requirements_check import clip, log_records, notice_texts, stored, title_of, warn_events
from test_rule_links import EMIRU, ok_get, page

USES_MEMBER_RULES = True  # conftest: this module gets the real memberrules.needed

CID = "cr-mr"
BASE_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2027-06-30T00:00:00+00:00"   # live well past the real clock too: loop passes run on the wall clock
BOTH = ["instagram", "youtube"]
MKT = "marketplace:contentrewards"
NOT_READ = "member rules not read"

MEMBER_CLEAN = ("Marathon Symbiosis Game Clipping Earn $1.80 per 1,000 verified views clipping official Bungie footage. "
                "Creator requirements: 1 requirement. Post your clips on TikTok, Instagram Reels or YouTube Shorts. "
                "Footage is linked below. Payments are made every Friday for approved clips.")
BAD_SOUND = "Official sound at 100% volume."
MEMBER_SOUND = MEMBER_CLEAN + " " + BAD_SOUND
MEMBER_FOLLOWERS = MEMBER_CLEAN + " Minimum 1,000 followers."
MEMBER_AGE = MEMBER_CLEAN + " Account must be at least 30 days old."
# the live sentence of the Marathon campaign, as the campaign page refused the clips
LIVE_REFUSAL = ("page doesnt meet the 2.5k follower requirement and hasn't been approved by a CI admin for this "
                "campaign")


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def mr():
    return importlib.import_module("autoclip.memberrules")


def cr_mod():
    return importlib.import_module("autoclip.submit.contentrewards")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10, clip_buffer=8)
    return e


def url_of(cid: str) -> str:
    return f"https://www.contentrewards.example/c/{cid}"


def add(env, cid: str = CID, score: float = 50.0, status: str = "joined", source: str = "contentrewards",
        brief: str = BASE_BRIEF, title: str | None = None, **over):
    """A campaign every account of the fleet can work on, live far into 2027."""
    c = make_campaign(id=cid, source=source, url=url_of(cid), title=title or title_of(cid), kind="clipping",
                      brief_text=brief, platforms=list(BOTH), cpm_by_platform={p: 3.0 for p in BOTH},
                      score=float(score), ends_at=FAR_END, **over)
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
    env.conn.commit()
    return c


def live(env, cid: str = CID) -> None:
    """Control: the campaign is live on the REAL clock (not ended, in a working status), so a pass would consider it."""
    c = stored(env, cid)
    ends = datetime.fromisoformat(c.ends_at)
    ends = ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)
    assert ends > datetime.now(timezone.utc), f"setup: {cid} ended {c.ends_at}"
    assert c.status in ("open", "picked", "joined"), f"setup: {cid} is {c.status}"


def put_member(env, cid: str = CID, text: str = MEMBER_CLEAN, at: datetime = NOW) -> None:
    mr().store(env.conn, cid, text, at)


def kv_raw(env, cid: str = CID):
    from autoclip import db

    return db.kv_get(env.conn, f"memberrules:{cid}")


def kv_rows(env) -> list[tuple]:
    return env.rows("SELECT key, value FROM kv ORDER BY key")


def member_keys(env) -> list[str]:
    return [r[0] for r in env.rows("SELECT key FROM kv WHERE key LIKE 'memberrules:%' ORDER BY key")]


def block(env, loop, cid: str = CID, now=NOW):
    return loop.campaign_block(env.conn, stored(env, cid), now)


class FakeReader:
    """read_member_page(cfg, campaign_url) -> object with status and text. `outcomes` maps a campaign id to
    (status, text) or an exception to raise; every other campaign gets `default`."""

    def __init__(self, outcomes=None, default=("ok", MEMBER_CLEAN)) -> None:
        self.outcomes = dict(outcomes or {})
        self.default = default
        self.ids: list[str] = []
        self.args: list[tuple] = []

    def __call__(self, *a, **k):
        url = next(x for x in [*a, *k.values()] if isinstance(x, str) and x.startswith("http"))
        cid = str(url).rsplit("/", 1)[-1]
        self.ids.append(cid)
        self.args.append(a)
        got = self.outcomes.get(cid, self.default)
        if isinstance(got, BaseException):
            raise got
        if got is None:
            return None
        status, text = got
        return SimpleNamespace(status=status, text=text)


def install_reader(monkeypatch, reader: FakeReader) -> FakeReader:
    """Make `contentrewards.read_member_page` the fake, wherever it is bound."""
    cr = cr_mod()
    real = getattr(cr, "read_member_page", None)
    monkeypatch.setattr(cr, "read_member_page", reader, raising=False)
    if real is not None:
        _patch_everywhere(monkeypatch, real, reader)
    return reader


class JoinStub:
    """join_campaign(cfg, url) -> a JoinResult-like object. `outcomes` maps a campaign id to (status, member_text)."""

    def __init__(self, outcomes=None, default=("joined", MEMBER_CLEAN), with_member_text: bool = True, **extra) -> None:
        self.outcomes = dict(outcomes or {})
        self.default = default
        self.with_member_text = with_member_text
        self.extra = extra
        self.ids: list[str] = []

    def __call__(self, *a, **k):
        url = next(x for x in [*a, *k.values()] if isinstance(x, str) and x.startswith("http"))
        cid = str(url).rsplit("/", 1)[-1]
        self.ids.append(cid)
        status, text = self.outcomes.get(cid, self.default)
        fields = dict(status=status, footage_urls=[], detail="stub", **self.extra)
        if self.with_member_text:
            fields["member_text"] = text
        return SimpleNamespace(**fields)


def install_join(monkeypatch, stub: JoinStub) -> JoinStub:
    cr = cr_mod()
    real = cr.join_campaign
    monkeypatch.setattr(cr, "join_campaign", stub)
    _patch_everywhere(monkeypatch, real, stub)
    return stub


def refresh(env, loop, reader, now=NOW, limit: int | None = None):
    kw = {} if limit is None else {"limit": limit}
    return loop.refresh_member_rules(env.conn, env.cfg, now, reader=reader, **kw)


def warns(env) -> list[dict]:
    return [r for r in log_records(env) if str(r.get("level", "")).lower() in ("warn", "warning")]


def passes(env, loop, n: int = 3) -> None:
    for _ in range(n):
        run_loop_once(env)
        loop.heavy_job(env.cfg)


# ================================================================================================================
# 1. JoinResult.member_text, MemberPage, the early exits of read_member_page
# ================================================================================================================
def test_a_join_result_has_an_empty_member_text_by_default_and_can_carry_one():
    from autoclip.submit.contentrewards import JoinResult

    assert JoinResult(status="joined").member_text == ""
    assert JoinResult("already_joined", ["https://example.com/a"], "ok").member_text == ""
    assert JoinResult(status="joined", member_text="Creator requirements").member_text == "Creator requirements"
    assert JoinResult(status="blocked").member_text == ""


def test_the_older_join_result_fields_are_still_there_next_to_member_text():
    from autoclip.submit.contentrewards import JoinResult

    res = JoinResult("joined", ["https://example.com/a"], "ok", member_text="t")
    assert (res.status, res.footage_urls, res.detail, res.requires_sound, res.member_text) == \
        ("joined", ["https://example.com/a"], "ok", False, "t")


def test_a_member_page_carries_a_status_and_a_text():
    page_ = cr_mod().MemberPage(status="ok", text="Creator requirements")
    assert page_.status == "ok" and page_.text == "Creator requirements"
    assert cr_mod().MemberPage(status="not_joined", text="").text == ""


def test_read_member_page_opens_nothing_while_the_pause_file_exists(env, browser):
    env.touch_pause()
    got = cr_mod().read_member_page(env.cfg, url_of(CID))
    assert got.status == "paused" and got.text == ""
    assert not browser.touched, f"no page may be opened under PAUSE: {browser.calls[:5]}"


def test_read_member_page_opens_nothing_while_the_marketplace_is_stopped(env, browser):
    env.seed.event(MKT, NOW - timedelta(hours=2), "login_required", "page showed sign in links")
    got = cr_mod().read_member_page(env.cfg, url_of(CID))
    assert got.status in ("blocked", "paused") and got.text == "", got
    assert not browser.touched, f"no page may be opened while the marketplace key is stopped: {browser.calls[:5]}"


def test_read_member_page_answers_paused_when_the_browser_profile_is_busy(env, browser, monkeypatch):
    from contextlib import contextmanager

    from autoclip.post import browser as B

    @contextmanager
    def busy(*a, **k):
        raise B.ProfileBusy("held")
        yield

    monkeypatch.setattr(B, "browser_locks", lambda *a, **k: busy())
    got = cr_mod().read_member_page(env.cfg, url_of(CID))
    assert got.status == "paused" and got.text == "", got
    assert not browser.touched


# ================================================================================================================
# 2. memberrules: store, stored, text, needed
# ================================================================================================================
def test_nothing_is_stored_for_a_campaign_that_was_never_read(env):
    add(env)
    assert mr().stored(env.conn, CID) is None
    assert mr().text(env.conn, stored(env, CID)) == ""
    assert kv_raw(env) is None


def test_store_keeps_the_text_and_the_time_for_that_campaign_only(env):
    add(env)
    add(env, "cr-other", 40.0)
    mr().store(env.conn, CID, MEMBER_CLEAN, NOW)
    got = mr().stored(env.conn, CID)
    assert set(got) == {"text", "at"} and got["text"] == MEMBER_CLEAN
    assert datetime.fromisoformat(got["at"]) == NOW
    assert mr().text(env.conn, stored(env, CID)) == MEMBER_CLEAN
    assert mr().stored(env.conn, "cr-other") is None and mr().text(env.conn, stored(env, "cr-other")) == ""


def test_the_entry_lives_in_the_kv_row_memberrules_colon_the_campaign_id_as_json(env):
    add(env)
    mr().store(env.conn, CID, MEMBER_CLEAN, NOW)
    assert member_keys(env) == [f"memberrules:{CID}"]
    data = json.loads(kv_raw(env))
    assert set(data) == {"text", "at"} and data["text"] == MEMBER_CLEAN


def test_an_entry_written_to_the_kv_row_by_hand_is_read_back(env):
    from autoclip import db

    add(env)
    db.kv_set(env.conn, f"memberrules:{CID}", json.dumps({"text": "Followers: 2,500", "at": iso(NOW)}))
    assert mr().stored(env.conn, CID) == {"text": "Followers: 2,500", "at": iso(NOW)}
    assert mr().text(env.conn, stored(env, CID)) == "Followers: 2,500"
    assert mr().needed(env.conn, stored(env, CID)) is False


def test_a_later_store_replaces_the_earlier_entry(env):
    add(env)
    mr().store(env.conn, CID, "first text", NOW)
    mr().store(env.conn, CID, "second text", NOW + timedelta(hours=3))
    got = mr().stored(env.conn, CID)
    assert got["text"] == "second text" and datetime.fromisoformat(got["at"]) == NOW + timedelta(hours=3)
    assert member_keys(env) == [f"memberrules:{CID}"]


STATUSES = ["joined", "open", "picked", "new", "applied", "rejected", "expired", "skipped", "archived"]


@pytest.mark.parametrize("has_text", [False, True], ids=["nothing-stored", "stored"])
@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("source", ["contentrewards", "whop", "clipfarm"])
def test_needed_is_true_only_for_a_joined_contentrewards_campaign_with_nothing_stored(env, source, status, has_text):
    add(env, source=source, status=status)
    if has_text:
        put_member(env)
    want = source == "contentrewards" and status == "joined" and not has_text
    assert mr().needed(env.conn, stored(env, CID)) is want, (source, status, has_text)


def test_a_stored_entry_is_never_needed_again_however_old_it_is(env):
    add(env)
    put_member(env, at=NOW - timedelta(days=90))
    assert mr().needed(env.conn, stored(env, CID)) is False


def test_needed_changes_nothing_and_touches_no_network(env, guards, browser):
    add(env)
    before = kv_rows(env)
    assert mr().needed(env.conn, stored(env, CID)) is True
    assert kv_rows(env) == before and guards.net == [] and guards.proc == [] and not browser.touched


def test_a_campaign_with_other_stored_text_but_not_its_own_is_still_needed(env):
    add(env)
    add(env, "cr-other", 40.0)
    put_member(env, "cr-other")
    assert mr().needed(env.conn, stored(env, CID)) is True
    assert mr().needed(env.conn, stored(env, "cr-other")) is False


# ================================================================================================================
# 3. the join step stores member_text (1.4)
# ================================================================================================================
@pytest.mark.parametrize("status", ["joined", "already_joined"])
def test_a_join_that_is_ok_stores_the_member_text_of_that_campaign(env, loop, monkeypatch, status):
    add(env, status="open", score=90.0)
    add(env, "cr-other", 40.0, status="open")
    install_join(monkeypatch, JoinStub({CID: (status, MEMBER_CLEAN)}))
    loop.join_stage(env.conn, env.cfg, CID)
    got = mr().stored(env.conn, CID)
    assert got is not None and got["text"] == MEMBER_CLEAN, got
    datetime.fromisoformat(got["at"])
    assert mr().stored(env.conn, "cr-other") is None


@pytest.mark.parametrize("status", ["blocked", "needs_owner", "failed_safe", "paused", "unknown_ui"])
def test_a_join_that_is_not_ok_stores_nothing_even_when_it_carries_text(env, loop, monkeypatch, status):
    add(env, status="open", score=90.0)
    stub = install_join(monkeypatch, JoinStub({CID: (status, MEMBER_CLEAN)}))
    loop.join_stage(env.conn, env.cfg, CID)
    assert stub.ids == [CID], "setup: the join ran"
    assert mr().stored(env.conn, CID) is None and member_keys(env) == []


def test_a_join_with_an_empty_member_text_stores_nothing(env, loop, monkeypatch):
    add(env, status="open", score=90.0)
    stub = install_join(monkeypatch, JoinStub({CID: ("joined", "")}))
    loop.join_stage(env.conn, env.cfg, CID)
    assert stub.ids == [CID] and mr().stored(env.conn, CID) is None and member_keys(env) == []


def test_a_join_result_without_a_member_text_field_is_still_a_join_and_stores_nothing(env, loop, monkeypatch):
    add(env, status="open", score=90.0)
    stub = install_join(monkeypatch, JoinStub(with_member_text=False))
    loop.join_stage(env.conn, env.cfg, CID)
    assert stub.ids == [CID] and member_keys(env) == []


def test_the_text_is_stored_even_when_the_same_join_also_says_a_sound_is_required(env, loop, monkeypatch):
    add(env, status="open", score=90.0)
    install_join(monkeypatch, JoinStub({CID: ("joined", MEMBER_CLEAN)}, requires_sound=True))
    loop.join_stage(env.conn, env.cfg, CID)
    got = mr().stored(env.conn, CID)
    assert got is not None and got["text"] == MEMBER_CLEAN, "stored before anything else is decided about the campaign"


def test_the_member_text_of_a_join_decides_the_block_at_once(env, loop, monkeypatch):
    add(env, "cr-good", 50.0, status="open")
    add(env, "cr-bad", 50.0, status="open")
    install_join(monkeypatch, JoinStub({"cr-good": ("joined", MEMBER_CLEAN), "cr-bad": ("joined", MEMBER_SOUND)}))
    loop.join_stage(env.conn, env.cfg, "cr-good")
    loop.join_stage(env.conn, env.cfg, "cr-bad")
    assert block(env, loop, "cr-good") is None
    assert block(env, loop, "cr-bad") == "requirements: required_sound"


def test_the_heavy_job_that_joins_a_campaign_stores_its_member_text(env, loop, monkeypatch):
    add(env, status="open", score=90.0)
    live(env)
    stub = install_join(monkeypatch, JoinStub())
    out = loop.heavy_job(env.cfg)
    assert stub.ids == [CID], f"setup: the heavy job joined the campaign: {out}"
    assert mr().stored(env.conn, CID)["text"] == MEMBER_CLEAN


# ================================================================================================================
# 4. loop.refresh_member_rules
# ================================================================================================================
def test_it_reads_a_needed_campaign_stores_the_text_and_returns_how_many(env, loop):
    add(env)
    reader = FakeReader()
    assert refresh(env, loop, reader) == 1
    assert reader.ids == [CID]
    got = mr().stored(env.conn, CID)
    assert got["text"] == MEMBER_CLEAN and datetime.fromisoformat(got["at"]) == NOW
    assert mr().needed(env.conn, stored(env, CID)) is False


def test_the_reader_gets_the_config_and_the_campaign_url(env, loop):
    add(env)
    reader = FakeReader()
    refresh(env, loop, reader)
    assert reader.args and reader.args[0][0] is env.cfg and url_of(CID) in reader.args[0]


def test_only_joined_contentrewards_campaigns_without_stored_text_are_read(env, loop):
    add(env, "cr-yes", 50.0)                                   # the one that is needed
    add(env, "cr-have", 60.0)
    put_member(env, "cr-have")                                 # joined, read already
    add(env, "cr-open", 70.0, status="open")
    add(env, "cr-picked", 70.0, status="picked")
    add(env, "cr-whop", 80.0, source="whop")
    reader = FakeReader()
    assert refresh(env, loop, reader, limit=10) == 1
    assert reader.ids == ["cr-yes"]
    for cid in ("cr-open", "cr-picked", "cr-whop"):
        assert mr().stored(env.conn, cid) is None, cid


def test_with_nothing_needed_it_reads_nothing_and_returns_zero(env, loop):
    add(env, "cr-open", 70.0, status="open")
    reader = FakeReader()
    assert refresh(env, loop, reader, limit=10) == 0 and reader.ids == []
    assert refresh(env, loop, reader, now=NOW + timedelta(days=2), limit=10) == 0 and reader.ids == []


def test_the_default_limit_is_two_and_the_default_reader_is_read_member_page(env, loop, monkeypatch):
    for i in range(5):
        add(env, f"cr-{i}", 50.0 - i, title=f"Show {i}")
    reader = install_reader(monkeypatch, FakeReader())
    assert loop.refresh_member_rules(env.conn, env.cfg, NOW) == 2
    assert len(reader.ids) == 2, reader.ids
    assert len(member_keys(env)) == 2


@pytest.mark.parametrize("limit, want", [(0, 0), (1, 1), (3, 3), (5, 5), (9, 5)])
def test_the_limit_stops_after_that_many_campaigns(env, loop, limit, want):
    for i in range(5):
        add(env, f"cr-{i}", 50.0 - i, title=f"Show {i}")
    reader = FakeReader()
    assert refresh(env, loop, reader, limit=limit) == want
    assert len(reader.ids) == want and len(member_keys(env)) == want


def seeded_by_posts(env):
    """Campaigns whose id order, score order and title order all differ from the posts order."""
    for cid, title, posts, score in [("cr-1", "Zulu Show", 0, 90.0), ("cr-2", "Alpha Show", 0, 80.0),
                                     ("cr-3", "Mid Show", 1, 70.0), ("cr-4", "Top Show", 3, 10.0),
                                     ("cr-5", "Second Show", 2, 20.0)]:
        add(env, cid, score, title=title)
        for i in range(posts):
            env.seed.post("ig1", NOW - timedelta(days=3, hours=i), campaign_id=cid)


def test_the_campaigns_with_most_posts_are_read_first_then_by_title(env, loop):
    seeded_by_posts(env)
    reader = FakeReader()
    assert refresh(env, loop, reader, limit=10) == 5
    assert reader.ids == ["cr-4", "cr-5", "cr-3", "cr-2", "cr-1"], reader.ids


def test_the_limit_takes_the_campaigns_with_most_posts(env, loop):
    seeded_by_posts(env)
    reader = FakeReader()
    assert refresh(env, loop, reader, limit=2) == 2
    assert reader.ids == ["cr-4", "cr-5"] and member_keys(env) == ["memberrules:cr-4", "memberrules:cr-5"]


@pytest.mark.parametrize("answer, stops", [("blocked", True), ("paused", True), ("not_joined", False),
                                           ("failed_safe", False)])
def test_the_pass_stops_at_the_first_blocked_or_paused_answer_and_goes_on_after_the_others(env, loop, answer, stops):
    seeded_by_posts(env)
    reader = FakeReader({"cr-5": (answer, "")})
    got = refresh(env, loop, reader, limit=10)
    if stops:
        assert reader.ids == ["cr-4", "cr-5"], reader.ids
        assert got == 1 and member_keys(env) == ["memberrules:cr-4"]
    else:
        assert reader.ids == ["cr-4", "cr-5", "cr-3", "cr-2", "cr-1"], reader.ids
        assert got == 4 and "memberrules:cr-5" not in member_keys(env)


def test_the_answer_that_stopped_the_pass_stores_nothing_and_the_next_pass_may_try_again(env, loop):
    seeded_by_posts(env)
    reader = FakeReader({"cr-5": ("paused", "")})
    refresh(env, loop, reader, limit=10)
    assert mr().stored(env.conn, "cr-5") is None
    reader.outcomes.clear()
    assert refresh(env, loop, reader, now=NOW + timedelta(hours=2), limit=10) == 4
    assert mr().stored(env.conn, "cr-5")["text"] == MEMBER_CLEAN


@pytest.mark.parametrize("status", ["not_joined", "failed_safe"])
def test_an_unread_campaign_is_tried_again_at_most_once_an_hour(env, loop, status):
    add(env)
    reader = FakeReader({CID: (status, "")})
    assert refresh(env, loop, reader) == 0 and reader.ids == [CID]
    assert mr().stored(env.conn, CID) is None
    for minutes in (1, 10, 30, 59):
        assert refresh(env, loop, reader, now=NOW + timedelta(minutes=minutes)) == 0
    assert reader.ids == [CID], "no second try inside the hour"
    assert refresh(env, loop, reader, now=NOW + timedelta(minutes=61)) == 0
    assert reader.ids == [CID, CID], "a second try after the hour"
    assert refresh(env, loop, reader, now=NOW + timedelta(minutes=120)) == 0
    assert reader.ids == [CID, CID], "the hour counts from the last try"
    reader.outcomes[CID] = ("ok", MEMBER_CLEAN)
    assert refresh(env, loop, reader, now=NOW + timedelta(minutes=122)) == 1
    assert reader.ids == [CID, CID, CID] and mr().stored(env.conn, CID)["text"] == MEMBER_CLEAN
    assert refresh(env, loop, reader, now=NOW + timedelta(days=1)) == 0 and len(reader.ids) == 3, "read: never again"


def test_the_hour_is_kept_per_campaign(env, loop):
    add(env, "cr-a", 50.0, title="Alpha")
    reader = FakeReader({"cr-a": ("not_joined", "")})
    assert refresh(env, loop, reader, limit=10) == 0 and reader.ids == ["cr-a"]
    add(env, "cr-b", 40.0, title="Bravo")
    assert refresh(env, loop, reader, now=NOW + timedelta(minutes=10), limit=10) == 1
    assert reader.ids == ["cr-a", "cr-b"], "the new campaign is read although the first one waits its hour"
    assert mr().stored(env.conn, "cr-b") is not None and mr().stored(env.conn, "cr-a") is None


@pytest.mark.parametrize("failure", [RuntimeError("boom"), OSError("down"), ValueError("bad page"), None,
                                     SimpleNamespace()], ids=["runtime", "oserror", "valueerror", "none", "no-fields"])
def test_a_reader_that_fails_never_makes_it_raise_and_is_a_warn_event(env, loop, failure):
    add(env)
    before = len(warns(env))
    if isinstance(failure, SimpleNamespace):
        reader = lambda *a, **k: failure          # noqa: E731  (an answer without status and text)
    else:
        reader = FakeReader({CID: failure})
    got = loop.refresh_member_rules(env.conn, env.cfg, NOW, reader=reader, limit=5)
    assert isinstance(got, int) and got == 0
    assert mr().stored(env.conn, CID) is None
    if isinstance(failure, BaseException):
        assert len(warns(env)) > before, "a failure is a warn event"


def test_an_error_inside_the_pass_is_a_warn_event_and_is_never_raised(env, loop):
    add(env)
    before = len(warns(env))
    env.conn.execute("DROP TABLE kv")
    env.conn.commit()
    got = loop.refresh_member_rules(env.conn, env.cfg, NOW, reader=FakeReader(), limit=5)
    assert isinstance(got, int) and got <= 1
    assert len(warns(env)) > before


def test_a_campaign_whose_read_failed_is_read_in_a_later_pass(env, loop):
    add(env, "cr-a", 50.0, title="Alpha")
    reader = FakeReader({"cr-a": RuntimeError("boom")})
    assert refresh(env, loop, reader, limit=10) in (0, 1)
    reader.outcomes.clear()
    refresh(env, loop, reader, now=NOW + timedelta(hours=2), limit=10)
    assert mr().stored(env.conn, "cr-a")["text"] == MEMBER_CLEAN


def test_it_touches_no_network_and_no_browser_when_given_a_reader(env, loop, guards, browser):
    add(env)
    refresh(env, loop, FakeReader())
    assert guards.net == [] and guards.proc == [] and not browser.touched


# ================================================================================================================
# 5. loop.campaign_block
# ================================================================================================================
def test_a_joined_contentrewards_campaign_with_nothing_stored_is_blocked_as_member_rules_not_read(env, loop):
    add(env)
    assert block(env, loop) == NOT_READ
    assert loop.campaign_block(env.conn, stored(env, CID)) == NOT_READ, "now is optional"


def test_once_the_member_text_is_stored_and_clean_it_is_not_blocked(env, loop):
    add(env)
    assert block(env, loop) == NOT_READ, "setup"
    put_member(env)
    assert block(env, loop) is None


@pytest.mark.parametrize("text, reason", [
    (MEMBER_SOUND, "requirements: required_sound"),
    (MEMBER_CLEAN + " Post on a dedicated account.", "requirements: dedicated_account"),
    (MEMBER_CLEAN + " Minimum account age: 60 days.", "requirements: account_minimum"),
    (MEMBER_CLEAN + " Account must be at least 30 days old.", "requirements: account_minimum"),
])
def test_a_code_found_only_in_the_member_text_blocks_like_one_in_the_brief(env, loop, text, reason):
    add(env)
    put_member(env, text=text)
    assert block(env, loop) == reason


def test_an_audience_rule_found_only_in_the_member_text_is_a_warning_and_does_not_block(env, loop):
    from autoclip import db

    add(env)
    put_member(env, text=MEMBER_CLEAN + " 60%+ Tier 1 audience.")
    # FR1/FR2: audience demand in member text now blocks until the user accepts rules_ok:<cid> (FR4)
    assert block(env, loop) == "unfair rules: audience_demand"
    db.kv_set(env.conn, f"rules_ok:{CID}", "1")
    assert block(env, loop) is None


def test_the_codes_of_the_brief_and_of_the_member_text_are_listed_together_in_order(env, loop):
    add(env, brief=BASE_BRIEF + " Post on a dedicated account.")
    put_member(env, text=MEMBER_CLEAN + " " + BAD_SOUND + " 60%+ Tier 1 audience.")
    assert block(env, loop) == "requirements: required_sound, dedicated_account", "the audience rule only warns"


def test_the_codes_of_the_brief_the_linked_page_and_the_member_text_are_judged_together(env, loop):
    from autoclip import rulelinks

    add(env, brief=f"{BASE_BRIEF} Post on a dedicated account. Rules: {EMIRU}")
    rulelinks.refresh(env.conn, stored(env, CID), NOW, get=ok_get(**{EMIRU: page(text=BAD_SOUND + " " + "x" * 220)}))
    put_member(env, text=MEMBER_CLEAN + " 60%+ Tier 1 audience.")
    assert block(env, loop) == "requirements: required_sound, dedicated_account", "the audience rule only warns"


def test_a_requirement_wins_over_member_rules_not_read(env, loop):
    add(env, brief=f"{BASE_BRIEF} {BAD_SOUND}")
    assert block(env, loop) == "requirements: required_sound", "nothing stored, a code in the brief"


def test_a_requirement_of_a_linked_page_wins_over_member_rules_not_read(env, loop):
    from autoclip import rulelinks

    add(env, brief=f"{BASE_BRIEF} Rules: {EMIRU}")
    rulelinks.refresh(env.conn, stored(env, CID), NOW, get=ok_get(**{EMIRU: page(text=BAD_SOUND + " " + "x" * 220)}))
    assert block(env, loop) == "requirements: required_sound"


def test_an_unread_rule_link_wins_over_member_rules_not_read_and_member_rules_follow_once_it_is_read(env, loop):
    from autoclip import rulelinks

    add(env, brief=f"{BASE_BRIEF} Rules: {EMIRU}")
    assert block(env, loop) == f"rules link not read: {EMIRU}"
    rulelinks.refresh(env.conn, stored(env, CID), NOW, get=ok_get(**{EMIRU: page()}))
    assert block(env, loop) == NOT_READ, "the link is read and clean, the member page is not"
    put_member(env)
    assert block(env, loop) is None


def test_an_unread_rule_link_still_wins_when_the_member_text_is_stored_and_clean(env, loop):
    add(env, brief=f"{BASE_BRIEF} Rules: {EMIRU}")
    put_member(env)
    assert block(env, loop) == f"rules link not read: {EMIRU}"


def test_all_three_at_once_requirements_come_first_then_the_unread_link_then_the_member_rules(env, loop):
    from autoclip import rulelinks

    add(env, brief=f"{BASE_BRIEF} Rules: {EMIRU} https://reachclipping.com/Second")
    rulelinks.refresh(env.conn, stored(env, CID), NOW,
                      get=ok_get(**{EMIRU: page(text=BAD_SOUND + " " + "x" * 220)}))      # the second stays unread
    assert block(env, loop) == "requirements: required_sound", "member rules not read, link unread, a code on a page"
    add(env, "cr-b", brief=f"{BASE_BRIEF} Rules: {EMIRU}")
    assert block(env, loop, "cr-b") == f"rules link not read: {EMIRU}", "unread link and unread member rules"


def test_member_rules_not_read_wins_over_the_live_sound_flag_and_the_flag_shows_once_they_are_read(env, loop):
    from autoclip import db

    add(env)
    db.kv_set(env.conn, f"requires_sound:{CID}", iso(NOW - timedelta(hours=2)))
    assert block(env, loop) == NOT_READ
    put_member(env)
    assert block(env, loop) == "required sound", "once the rules are read the flag shows again"


@pytest.mark.parametrize("source, status", [("whop", "joined"), ("clipfarm", "joined"), ("contentrewards", "open"),
                                            ("contentrewards", "picked"), ("contentrewards", "new")])
def test_a_campaign_that_does_not_need_member_rules_is_blocked_exactly_as_before(env, loop, source, status):
    add(env, source=source, status=status)
    assert block(env, loop) is None
    add(env, "cr-req", source=source, status=status, brief=f"{BASE_BRIEF} {BAD_SOUND}")
    assert block(env, loop, "cr-req") == "requirements: required_sound"


def test_the_control_for_the_row_above_a_joined_contentrewards_campaign_is_blocked(env, loop):
    add(env, source="contentrewards", status="joined")
    add(env, "cr-whop", source="whop", status="joined")
    assert block(env, loop) == NOT_READ and block(env, loop, "cr-whop") is None


def test_the_block_does_not_depend_on_the_time_given(env, loop):
    add(env)
    assert block(env, loop, now=NOW) == NOT_READ
    assert block(env, loop, now=NOW + timedelta(days=30)) == NOT_READ
    put_member(env)
    assert block(env, loop, now=NOW + timedelta(days=30)) is None, "stored text does not expire"


def test_campaign_block_never_reads_a_page_stores_nothing_and_touches_no_network(env, loop, guards, browser, monkeypatch):
    add(env)
    reader = install_reader(monkeypatch, FakeReader())
    before = kv_rows(env)
    assert block(env, loop) == NOT_READ
    assert reader.ids == [] and kv_rows(env) == before
    assert guards.net == [] and guards.proc == [] and not browser.touched


# ================================================================================================================
# 6. a real loop pass
# ================================================================================================================
KINDS = ["fetch", "clip", "post"]


def kind_world(env, tmp_path, monkeypatch, kind: str):
    """One joined Content Rewards campaign with the work a pass would do for `kind`, and recorders for all three."""
    add(env, CID, 90.0, status="joined")
    live(env)
    if kind == "clip":
        add_sources(env, CID, 1)
    if kind == "post":
        clip(env, tmp_path, CID, "a", 80.0)
    return SimpleNamespace(
        fetches=install_fetch(monkeypatch, env, tmp_path, per_campaign=1),
        clips=install_clip(monkeypatch, default="ok"),
        spy=install_post_spy(monkeypatch),
    )


def did(kind: str, w) -> bool:
    return bool({"fetch": w.fetches["ids"], "clip": w.clips["shas"], "post": w.spy.calls}[kind])


def did_anything(w) -> bool:
    return any(did(k, w) for k in KINDS)


@pytest.mark.parametrize("kind", KINDS)
def test_a_joined_campaign_with_nothing_stored_is_not_worked_and_is_once_its_member_page_is_stored_and_clean(
        env, loop, tmp_path, monkeypatch, kind):
    w = kind_world(env, tmp_path, monkeypatch, kind)
    install_reader(monkeypatch, FakeReader({CID: ("not_joined", "")}))
    passes(env, loop)
    assert not did_anything(w), f"fetched, clipped or posted before its member rules were read: {kind}"
    put_member(env)
    passes(env, loop)
    assert did(kind, w), f"control: the same world works the campaign once the member text is stored: {kind}"


@pytest.mark.parametrize("kind", KINDS)
def test_the_pass_itself_reads_the_member_page_then_works_the_campaign(env, loop, tmp_path, monkeypatch, kind):
    w = kind_world(env, tmp_path, monkeypatch, kind)
    reader = install_reader(monkeypatch, FakeReader())
    passes(env, loop)
    assert reader.ids == [CID], "read once, then never again"
    assert mr().stored(env.conn, CID)["text"] == MEMBER_CLEAN
    assert did(kind, w), f"the campaign was read and clean, so it is worked: {kind}"


@pytest.mark.parametrize("kind", KINDS)
def test_a_campaign_whose_member_page_holds_a_requirement_is_read_and_still_never_worked(env, loop, tmp_path,
                                                                                         monkeypatch, kind):
    w = kind_world(env, tmp_path, monkeypatch, kind)
    reader = install_reader(monkeypatch, FakeReader({CID: ("ok", MEMBER_AGE)}))
    passes(env, loop)
    assert reader.ids == [CID] and mr().stored(env.conn, CID)["text"] == MEMBER_AGE, "setup: it was read"
    assert not did_anything(w), "its member rules cannot be met"
    assert block(env, loop) == "requirements: account_minimum"
    if kind == "post":
        assert env.rows("SELECT status FROM clips WHERE campaign_id=?", (CID,)) == [("ready",)], "the clip is left alone"
        assert env.rows("SELECT COUNT(*) FROM posts") == [(0,)]


def test_the_live_case_a_joined_campaign_whose_member_page_demands_followers_is_never_posted(env, loop, tmp_path,
                                                                                            monkeypatch):
    """The Marathon Symbiosis case (CR12): member page lists a 2,500 follower minimum, refusing accounts below 2,500."""
    from autoclip import compliance, db, requirements

    w = kind_world(env, tmp_path, monkeypatch, "post")
    member = ("Marathon Symbiosis Game Clipping Earn $1.80 per 1,000 verified views. Creator requirements: "
              "1 requirement Followers: 2,500 Post on TikTok, Reels or Shorts with your own captions.")
    install_reader(monkeypatch, FakeReader({CID: ("ok", member)}))
    passes(env, loop)
    assert mr().stored(env.conn, CID)["text"] == member
    assert requirements.follower_floor(member) == 2500
    assert block(env, loop) is None
    assert not did_anything(w), "accounts below 2,500 followers must not post"
    c = db.get_campaign(env.conn, CID)
    acct = env.cfg.accounts[0]
    assert "min_followers_unmet:2499<2500" in compliance.check_campaign_for_account(
        c, acct, follower_count=2499, conn=env.conn, rules_text=member
    )
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=2500, conn=env.conn, rules_text=member)
    )


def test_the_live_refusal_sentence_in_the_member_text_blocks_the_campaign(env, loop):
    from autoclip import compliance, db, requirements

    add(env)
    put_member(env, text=MEMBER_CLEAN + " " + LIVE_REFUSAL)
    c = db.get_campaign(env.conn, CID)
    text = mr().text(env.conn, c)
    assert requirements.follower_floor(text) == 2500
    assert block(env, loop) is None
    acct = env.cfg.accounts[0]
    assert "min_followers_unmet:2499<2500" in compliance.check_campaign_for_account(
        c, acct, follower_count=2499, conn=env.conn, rules_text=text
    )
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=2500, conn=env.conn, rules_text=text)
    )


def test_a_follower_minimum_found_only_in_the_member_text_refuses_only_accounts_below_it(env, loop):
    from autoclip import compliance, db, requirements

    add(env)
    put_member(env, text=MEMBER_FOLLOWERS)
    assert block(env, loop) is None
    c = db.get_campaign(env.conn, CID)
    text = mr().text(env.conn, c)
    assert requirements.follower_floor(text) == 1000
    acct = env.cfg.accounts[0]
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(
        c, acct, follower_count=999, conn=env.conn, rules_text=text
    )
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c, acct, follower_count=1000, conn=env.conn, rules_text=text)
    )


def test_a_joined_campaign_of_another_source_is_worked_without_any_member_text(env, loop, tmp_path, monkeypatch):
    add(env, CID, 90.0, status="joined", source="whop")
    live(env)
    w = SimpleNamespace(fetches=install_fetch(monkeypatch, env, tmp_path, per_campaign=1),
                        clips=install_clip(monkeypatch, default="ok"), spy=install_post_spy(monkeypatch))
    reader = install_reader(monkeypatch, FakeReader())
    passes(env, loop)
    assert did("fetch", w), "control: an ordinary joined campaign is worked"
    assert reader.ids == [] and member_keys(env) == []


def test_an_open_campaign_is_joined_not_read_and_the_join_keeps_its_text(env, loop, monkeypatch):
    add(env, CID, 90.0, status="open")
    live(env)
    stub = install_join(monkeypatch, JoinStub())
    reader = install_reader(monkeypatch, FakeReader())
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW)[0] == "join", "setup: an open campaign is joined first"
    loop.heavy_job(env.cfg)
    assert stub.ids == [CID] and reader.ids == [] and mr().stored(env.conn, CID)["text"] == MEMBER_CLEAN


def test_the_picker_hands_out_nothing_for_a_joined_campaign_until_its_member_text_is_stored(env, loop):
    add(env, CID, 50.0)
    assert loop.pick_heavy_job(env.conn, env.cfg, NOW) is None, "nothing may be fetched for it"
    put_member(env)
    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job is not None and job[0] == "fetch", job


def test_the_post_stage_skips_the_clip_until_the_member_text_is_stored(world):
    world.podcast(CID, "Podcast Member", status="joined", ends_at=FAR_END)
    clip_id = world.clip(CID, "a")
    assert world.stage("ig1")["action"] == "skip", "member rules not read: nothing is posted"
    mr().store(world.env.conn, CID, MEMBER_CLEAN, NOW)
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == clip_id, res


def test_the_post_stage_skips_the_clip_when_the_member_text_holds_a_requirement(world):
    world.podcast(CID, "Podcast Member", status="joined", ends_at=FAR_END)
    world.clip(CID, "a")
    mr().store(world.env.conn, CID, MEMBER_SOUND, NOW)
    assert world.stage("ig1")["action"] == "skip"


# ================================================================================================================
# 7. the main loop
# ================================================================================================================
def spy_pass(monkeypatch, loop):
    """Record "refresh" (loop.refresh_member_rules) and "pick" (loop.pick_heavy_job) in call order."""
    events: list[str] = []
    real_refresh, real_pick = loop.refresh_member_rules, loop.pick_heavy_job

    def refresh_spy(*a, **k):
        events.append("refresh")
        return real_refresh(*a, **k)

    def pick_spy(*a, **k):
        events.append("pick")
        return real_pick(*a, **k)

    _patch_everywhere(monkeypatch, real_refresh, refresh_spy)
    _patch_everywhere(monkeypatch, real_pick, pick_spy)
    return events


def test_the_main_loop_reads_member_rules_once_per_pass_before_it_picks_heavy_work(env, loop, monkeypatch):
    add(env, CID, 70.0)
    live(env)
    reader = install_reader(monkeypatch, FakeReader())
    events = spy_pass(monkeypatch, loop)
    run_loop_once(env)
    assert events.count("refresh") == 1, f"once per pass: {events}"
    assert "pick" in events, "setup: the pass looked for heavy work"
    assert events.index("refresh") < events.index("pick"), f"read before heavy work is picked: {events}"
    assert reader.ids == [CID], "the joined campaign was read within the one pass"
    assert mr().stored(env.conn, CID)["text"] == MEMBER_CLEAN


def test_one_pass_reads_at_most_two_campaigns(env, loop, monkeypatch):
    for i in range(4):
        add(env, f"cr-{i}", 50.0 - i, title=f"Show {i}")
        live(env, f"cr-{i}")
    reader = install_reader(monkeypatch, FakeReader())
    run_loop_once(env)
    assert len(reader.ids) == 2, reader.ids
    run_loop_once(env)
    assert len(reader.ids) == 4 and len(set(reader.ids)) == 4, "the next pass reads the next two"


def test_the_main_loop_does_not_read_member_rules_while_the_pause_file_exists(env, loop, monkeypatch):
    add(env, CID, 70.0)
    live(env)
    reader = install_reader(monkeypatch, FakeReader())
    pause = env.touch_pause()
    run_loop_once(env)
    run_loop_once(env)
    assert reader.ids == [] and member_keys(env) == [], "no page is read under PAUSE"
    pause.unlink()
    run_loop_once(env)
    assert reader.ids == [CID], "control: the same world reads it once PAUSE is gone"


def test_the_main_loop_does_not_read_member_rules_while_the_marketplace_key_is_stopped(env, loop, monkeypatch):
    add(env, CID, 70.0)
    live(env)
    reader = install_reader(monkeypatch, FakeReader())
    env.seed.event(MKT, NOW - timedelta(hours=2), "login_required", "page showed sign in links")
    run_loop_once(env)
    run_loop_once(env)
    assert reader.ids == [] and member_keys(env) == [], "no page is read while the marketplace session is stopped"
    env.seed.event(MKT, NOW - timedelta(minutes=30), "resumed", "owner signed in again")
    run_loop_once(env)
    assert reader.ids == [CID], "control: the same world reads it once the stop is lifted"


def test_a_stop_of_another_marketplace_key_does_not_hold_the_reading(env, loop, monkeypatch):
    add(env, CID, 70.0)
    live(env)
    reader = install_reader(monkeypatch, FakeReader())
    env.seed.event("marketplace:whop", NOW - timedelta(hours=2), "login_required", "page showed sign in links")
    run_loop_once(env)
    assert reader.ids == [CID]


def test_the_main_loop_survives_a_reader_that_raises(env, loop, monkeypatch):
    add(env, CID, 70.0)
    live(env)
    install_reader(monkeypatch, FakeReader({CID: RuntimeError("page exploded")}))
    run_loop_once(env)          # an exception that escapes is a test failure
    assert mr().stored(env.conn, CID) is None and block(env, loop) == NOT_READ


# ================================================================================================================
# 8. the notice and the warn event, once
# ================================================================================================================
def test_a_joined_campaign_whose_member_rules_are_not_read_tells_the_owner_once_and_logs_one_warn(env, loop,
                                                                                                   monkeypatch):
    add(env, CID, 90.0)
    live(env)
    reader = install_reader(monkeypatch, FakeReader({CID: ("not_joined", "")}))
    title = title_of(CID)
    assert notice_texts(env, title) == [] and warn_events(env, CID) == []
    run_loop_once(env)
    assert len(warn_events(env, CID)) == 1, warn_events(env, CID)
    assert warn_events(env, CID)[0].get("reason") == NOT_READ
    assert len(notice_texts(env, title)) == 1, notice_texts(env, title)
    for _ in range(3):
        run_loop_once(env)
    assert len(warn_events(env, CID)) == 1 and len(notice_texts(env, title)) == 1, "later passes are silent"
    assert reader.ids == [CID], "and the page is tried at most once an hour"


def test_a_joined_campaign_with_clean_member_rules_gets_no_notice_and_no_warn(env, loop, monkeypatch):
    add(env, CID, 90.0)
    live(env)
    install_reader(monkeypatch, FakeReader())
    for _ in range(2):
        run_loop_once(env)
    assert mr().stored(env.conn, CID) is not None and block(env, loop) is None, "setup: read and clean"
    assert warn_events(env, CID) == [] and notice_texts(env, title_of(CID)) == []


def test_a_joined_campaign_blocked_by_a_requirement_of_its_member_text_is_reported_with_that_reason(env, loop,
                                                                                                   monkeypatch):
    add(env, CID, 90.0)
    live(env)
    install_reader(monkeypatch, FakeReader({CID: ("ok", MEMBER_SOUND)}))
    for _ in range(3):
        run_loop_once(env)
    (event,) = warn_events(env, CID)
    assert event.get("reason") == "requirements: required_sound"
    assert len(notice_texts(env, title_of(CID))) == 1


def test_a_campaign_that_does_not_need_member_rules_is_not_reported(env, loop, monkeypatch):
    add(env, CID, 90.0, status="joined", source="whop")
    live(env)
    install_reader(monkeypatch, FakeReader())
    run_loop_once(env)
    assert warn_events(env, CID) == [] and notice_texts(env, title_of(CID)) == []


# ================================================================================================================
# 9. the remote status
# ================================================================================================================
def entries(world) -> dict:
    return {e["id"]: e for e in world.tick()["campaigns"]}


def listed(world, cid: str, title: str, status: str = "joined", **over):
    """A campaign with a ready clip, so the status lists it whatever its status."""
    world.podcast(cid, title, status=status, ends_at=FAR_END, **over)
    world.clip(cid, "a")


def test_member_rules_is_unread_read_or_not_applicable(world):
    listed(world, "cr-unread", "Show Unread")
    listed(world, "cr-read", "Show Read")
    mr().store(world.env.conn, "cr-read", MEMBER_CLEAN, NOW)
    listed(world, "cr-whop", "Show Whop", source="whop")
    listed(world, "cr-open", "Show Open", status="open")
    listed(world, "cr-picked", "Show Picked", status="picked")
    got = {cid: e["member_rules"] for cid, e in entries(world).items()}
    assert got == {"cr-unread": "unread", "cr-read": "read", "cr-whop": "n/a", "cr-open": "n/a", "cr-picked": "n/a"}


def test_every_campaign_entry_has_a_member_rules_string_of_the_three_values(world):
    listed(world, "cr-a", "Show A")
    listed(world, "cr-b", "Show B", source="whop")
    for e in world.tick()["campaigns"]:
        assert e["member_rules"] in ("read", "unread", "n/a") and isinstance(e["member_rules"], str)


def test_member_rules_turns_from_unread_to_read_when_the_text_is_stored(world):
    listed(world, "cr-a", "Show A")
    assert entries(world)["cr-a"]["member_rules"] == "unread"
    mr().store(world.env.conn, "cr-a", MEMBER_CLEAN, NOW)
    assert entries(world)["cr-a"]["member_rules"] == "read"


def test_blocked_shows_member_rules_not_read_and_then_the_requirement_of_the_member_text(world):
    listed(world, "cr-a", "Show A")
    assert entries(world)["cr-a"]["blocked"] == NOT_READ
    mr().store(world.env.conn, "cr-a", MEMBER_SOUND, NOW)
    assert entries(world)["cr-a"]["blocked"] == "requirements: required_sound"
    mr().store(world.env.conn, "cr-a", MEMBER_CLEAN, NOW)
    assert entries(world)["cr-a"]["blocked"] == ""


def test_the_other_campaign_keys_are_still_in_the_entry(world):
    listed(world, "cr-a", "Show A")
    (e,) = world.tick()["campaigns"]
    for key in ("id", "title", "niche", "status", "platforms", "requires_sound", "ready", "posted", "posts",
                "requirements", "blocked", "min_views", "cpm", "max_payout", "rule_links"):
        assert key in e, key


def test_the_tick_never_reads_a_member_page_and_stores_nothing(world, guards, browser, monkeypatch):
    from autoclip import loop as loopmod

    listed(world, "cr-a", "Show A")
    reader = install_reader(monkeypatch, FakeReader())

    def boom(*a, **k):
        raise AssertionError("the tick must not read member rules")

    monkeypatch.setattr(loopmod, "refresh_member_rules", boom, raising=False)
    before = kv_rows(world.env)
    st = world.tick()
    assert errors_of(st) == []
    assert st["campaigns"][0]["member_rules"] == "unread"
    assert reader.ids == [] and kv_rows(world.env) == before and member_keys(world.env) == []
    assert guards.net == [] and guards.proc == [] and not browser.touched


def test_the_post_plan_never_reads_a_member_page(world, guards, browser, monkeypatch):
    from autoclip import loop as loopmod

    listed(world, "cr-a", "Show A")
    reader = install_reader(monkeypatch, FakeReader())

    def boom(*a, **k):
        raise AssertionError("the post plan must not read member rules")

    monkeypatch.setattr(loopmod, "refresh_member_rules", boom, raising=False)
    plan = world.tick()["post_plan"]
    assert plan and all(p["action"] == "skip" for p in plan if p["active"]), "member rules not read: nothing would post"
    world.stage("ig1")
    assert reader.ids == [] and member_keys(world.env) == [] and not browser.touched


def test_the_post_plan_would_post_once_the_member_text_is_stored(world):
    listed(world, "cr-a", "Show A")
    assert world.tick()["post_plan"][0]["action"] == "skip"
    mr().store(world.env.conn, "cr-a", MEMBER_CLEAN, NOW)
    assert world.tick()["post_plan"][0]["action"] == "would_post"
