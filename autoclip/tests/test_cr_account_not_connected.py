"""Content Rewards "account not connected": the flag, the planner hold, the owner notice, self-heal, the report (ROUND-SPEC Part A, A3 and A4).

The refusal itself (how the form is read, the `expired` ending) is in test_cr_account_not_connected_form.py. Here:

  A3. kv `cr_connect_needed:<account_id>` = {"platform", "text", "ts"}. While it is younger than 12 hours the post planner
      does not post from that account to any Content Rewards campaign: the plan entry has action `skip` and a reason that
      starts with `account not connected on Content Rewards`; other accounts, and the same account on campaigns of other
      sources (clipster, vyro), are not affected; the check comes before a pacing slot is consumed and before any browser
      profile is opened. At 12 hours or older the account may post again (one probe); a new refusal rewrites the flag with
      a new `ts`; a submission from that account that ends `submitted` deletes the flag; removing the entry by hand lifts
      the hold at once.
  A4. One event, level `warn`, message `submit refused: account not connected`, with account_id, post_id, campaign_id,
      platform and notify_owner=True; a later refusal for the same account while a flag younger than 12 hours exists logs
      it with notify_owner=False. Not a lane failure: nothing for self-heal (no signature count, no bundle, no fixer run),
      never mutes `submit:contentrewards`; after any number of Instagram refusals a YouTube post published afterwards is
      still submitted in the same or the next submit stage. The remote status `blocks` list gains an entry containing the
      account id and the words `not connected on Content Rewards` for as long as the flag is younger than 12 hours.

Harness. The planner and the status report are driven without any browser through the same world as
test_remote_visibility.py and test_marketplace_stop_holds_posts.py (the oracle for a plan entry is the real
`loop.post_stage(..., dry_run=True)` and the remote tick). Everything that needs a refusal or an acceptance uses the REAL
patchright and Chrome (headless) against the fake contentrewards.com of the form tests and the real `loop.submit_stage`.
This module needs a real browser, so (like the other real-browser modules) it overrides the conftest guard; a launch
tripwire records any process that would start a fixer or an agent and fails the self-heal tests if one starts.

What the spec leaves open and these tests do not pin: the log record layout beyond the message, the level and the field
names the spec lists (a field is looked up at the top of the record or one level down), the wording of the status report
entry beyond the account id and the words `not connected on Content Rewards`, and the order of the `blocks` entries.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta

import pytest

from conftest import iso
from loopkit import install_post_spy, neutralize_stages, utcnow
from test_cr_account_not_connected_form import (  # noqa: F401  (fixtures re-exported on purpose)
    FINAL,
    FLAG_PREFIX,
    MESSAGE,
    PREFIX,
    SENTENCE,
    NotConnectedSite,
    env,
    flag_json,
    flag_of,
    guards,
    make_post,
    parse_ts,
    refusal_events,
    run_stage,
    sub_state,
)
from test_remote import Desk, NOW
from test_remote_visibility import MUSIC_NICHE, World, plan_of  # noqa: F401

WORDS = "not connected on Content Rewards"
FAR = "2027-06-30T00:00:00+00:00"
BOTH = ["instagram", "youtube"]
MKT = "marketplace:contentrewards"
EM_DASH = chr(0x2014)


# ------------------------------------------------------------------------------------------------ the fleet (no browser)
@pytest.fixture
def fleet(make_env, tmp_path, monkeypatch, public):
    """ig1 and ig2 (Instagram) and yt1 (YouTube), all podcasts, all active. Same Desk and World as the visibility suites."""
    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": MUSIC_NICHE, "created_at": created},
    ]
    e = make_env(accounts)
    neutralize_stages(monkeypatch)
    return World(e, Desk(e, tmp_path, monkeypatch), tmp_path)


def set_flag(world, account: str, age: timedelta, platform: str = "instagram", text: str = SENTENCE) -> None:
    from autoclip import db

    db.kv_set(world.env.conn, FLAG_PREFIX + account,
              json.dumps({"platform": platform, "text": text, "ts": iso(NOW - age)}))


def lift_by_hand(world, account: str) -> None:
    world.env.conn.execute("DELETE FROM kv WHERE key=?", (FLAG_PREFIX + account,))
    world.env.conn.commit()


def allow_sources(monkeypatch, names=("vyro", "clipster")) -> None:
    """Treat these sources as submittable so the tests of the hold stay about the account flag, not about the submitter."""
    from autoclip import submit

    orig = getattr(submit, "can_submit", None)
    if orig is None:
        return

    def wrapped(source: str) -> bool:
        if str(source or "").strip().lower() in names:
            return True
        return orig(source)

    monkeypatch.setattr(submit, "can_submit", wrapped)
    for name, mod in list(sys.modules.items()):
        if mod is not None and (name == "autoclip" or name.startswith("autoclip.")):
            for attr, val in list(vars(mod).items()):
                if val is orig:
                    monkeypatch.setattr(mod, attr, wrapped)


def other_source(world, cid: str, source: str):
    import hashlib
    from pathlib import Path
    from autoclip import clipsterbrief, db

    over = {"source": source, "ends_at": FAR}
    if source == "vyro":
        # AQ1: Vyro defaults to person-led unless the owner opted into automatic mode.
        db.kv_set(world.env.conn, "approval_mode:vyro", "automatic")
    elif source == "clipster":
        # CB1: Clipster campaigns require a complete public brief snapshot.
        over["score_factors"] = {"clipster_brief": clipsterbrief.snapshot([], complete=True)}
    c = world.podcast(cid, f"Podcast {cid}", **over)
    clips = world.clips_for_both(cid, "a")
    if source == "clipster":
        # CB4: Clipster clips require matching brief revision and clip sha256 evidence on disk.
        rev = clipsterbrief.revision(c)
        for clip_id in clips.values():
            mp4 = Path(world.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0])
            ev = {
                "clipster_brief_revision": rev,
                "clip_sha256": hashlib.sha256(mp4.read_bytes()).hexdigest(),
            }
            mp4.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    return c


# ================================================================================================================
# setup sanity
# ================================================================================================================
def test_setup_without_a_flag_all_three_accounts_would_post_to_a_content_rewards_campaign(fleet):
    fleet.baseline()
    for account in ("ig1", "ig2", "yt1"):
        assert fleet.stage(account)["action"] == "would_post", account


# ================================================================================================================
# A3: the planner holds the account
# ================================================================================================================
def test_a_fresh_flag_makes_the_planner_skip_the_account_for_content_rewards_and_nobody_else(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))

    entry = fleet.stage("ig1")
    assert entry["action"] == "skip", entry
    assert str(entry["reason"]).startswith(PREFIX), entry
    assert fleet.stage("ig2")["action"] == "would_post", "another Instagram account is not held"
    assert fleet.stage("yt1")["action"] == "would_post", "the YouTube account is not held"


def test_the_remote_plan_shows_the_same_hold(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))
    plan = plan_of(fleet.tick())
    assert plan["ig1"]["action"] == "skip" and str(plan["ig1"]["reason"]).startswith(PREFIX), plan["ig1"]
    assert plan["ig1"]["reason"] == fleet.stage("ig1")["reason"], "the status and the post stage give one reason"
    assert plan["ig2"]["action"] == "would_post" and plan["yt1"]["action"] == "would_post"


@pytest.mark.parametrize("age, held", [
    (timedelta(minutes=1), True),
    (timedelta(hours=11), True),
    (timedelta(hours=11, minutes=59, seconds=30), True),
    (timedelta(hours=12), False),
    (timedelta(hours=12, minutes=1), False),
    (timedelta(hours=13), False),
    (timedelta(days=3), False),
], ids=["1min", "11h", "11h59m30s", "exactly12h", "12h01m", "13h", "3d"])
def test_the_hold_lasts_twelve_hours_and_the_account_may_post_again_at_twelve(fleet, age, held):
    fleet.baseline()
    set_flag(fleet, "ig1", age)
    entry = fleet.stage("ig1")
    if held:
        assert entry["action"] == "skip" and str(entry["reason"]).startswith(PREFIX), entry
    else:
        assert entry["action"] == "would_post", f"the flag is {age} old and must not hold the account: {entry}"


def test_removing_the_entry_by_hand_lifts_the_hold_at_once(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))
    assert fleet.stage("ig1")["action"] == "skip", "setup: held"
    lift_by_hand(fleet, "ig1")
    assert fleet.stage("ig1")["action"] == "would_post"
    assert plan_of(fleet.tick())["ig1"]["action"] == "would_post"


def test_the_flag_of_another_account_does_not_hold_this_one(fleet):
    fleet.baseline()
    set_flag(fleet, "ig2", timedelta(hours=1))
    assert fleet.stage("ig1")["action"] == "would_post"
    assert fleet.stage("ig2")["action"] == "skip" and str(fleet.stage("ig2")["reason"]).startswith(PREFIX)


def link_vyro(world, account_id: str = "ig1", platform: str = "instagram", handle: str = "ig1_vyro") -> None:
    from autoclip.submit import vyro as submit_vyro

    for a in world.env.cfg.accounts:
        if a.id == account_id:
            a.handle = handle
    cfg_path = world.env.home / "accounts.yaml"
    if cfg_path.exists():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        for a in raw.get("accounts", []):
            if a.get("id") == account_id:
                a["handle"] = handle
        cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    submit_vyro.note_linked(
        world.env.conn,
        {"data": [{"platform": platform, "handle": handle, "status": {"id": "active"}}]},
    )


@pytest.mark.parametrize("source", ["vyro", "clipster"])
def test_the_same_account_still_posts_to_campaigns_of_other_sources(fleet, monkeypatch, source):
    allow_sources(monkeypatch)
    other_source(fleet, "oth-1", source)
    if source == "vyro":
        # LK3-LK5: Vyro requires a linked active account before a campaign is eligible.
        unlinked = fleet.stage("ig1")
        assert unlinked["action"] == "skip", unlinked
        link_vyro(fleet)
    before = fleet.stage("ig1")
    assert before["action"] == "would_post", f"setup: the {source} campaign is postable: {before}"
    set_flag(fleet, "ig1", timedelta(hours=1))
    after = fleet.stage("ig1")
    assert after["action"] == "would_post", f"a Content Rewards flag held a {source} campaign: {after}"
    assert after.get("clip") == before.get("clip"), (before, after)
    assert plan_of(fleet.tick())["ig1"]["action"] == "would_post"


def test_a_held_account_with_both_a_content_rewards_and_a_vyro_campaign_posts_to_vyro(fleet, monkeypatch):
    allow_sources(monkeypatch)
    fleet.baseline()  # the Content Rewards campaign cr-base with its clips
    other_source(fleet, "vy-1", "vyro")
    link_vyro(fleet)
    set_flag(fleet, "ig1", timedelta(hours=1))
    entry = fleet.stage("ig1")
    assert entry["action"] == "would_post", entry
    picked = fleet.env.rows("SELECT campaign_id FROM clips WHERE id=?", (entry["clip"],))
    assert picked == [("vy-1",)], f"the held account must not be sent to the Content Rewards campaign: {entry}"
    plan = plan_of(fleet.tick())["ig1"]
    assert plan["action"] == "would_post" and "vy-1" in json.dumps(plan.get("campaign"), default=str), plan
    assert fleet.stage("ig2")["action"] == "would_post", "control: an unheld account is unaffected"


def test_the_real_post_stage_does_not_post_open_a_browser_or_use_up_a_slot_for_a_held_account(fleet, browser):
    from autoclip import loop

    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))
    spy = install_post_spy(fleet.desk.mp)
    out = loop.post_stage(fleet.env.conn, fleet.env.cfg, now=NOW, account_id="ig1")

    assert out and out[0]["action"] == "skip" and str(out[0]["reason"]).startswith(PREFIX), out
    assert spy.calls == [], "the poster was reached for a held account"
    assert not browser.touched, f"a browser profile was opened for a held account: {browser.calls[:5]}"
    assert fleet.env.rows("SELECT COUNT(*) FROM posts") == [(0,)]
    assert {r[0] for r in fleet.env.rows("SELECT status FROM clips")} == {"ready"}

    # nothing was used up: the moment the hold is lifted the same account posts in the same pass (no slot, no cooldown)
    lift_by_hand(fleet, "ig1")
    out2 = loop.post_stage(fleet.env.conn, fleet.env.cfg, now=NOW, account_id="ig1")
    assert out2 and out2[0]["action"] == "post", out2
    assert len(spy.calls) == 1 and spy.calls[0]["account_id"] == "ig1"


# ================================================================================================================
# A4: the remote status lists the flag in blocks
# ================================================================================================================
def blocks_with(st: dict, account: str) -> list[dict]:
    return [e for e in st["blocks"] if account in json.dumps(e, default=str) and WORDS in json.dumps(e, default=str)]


def test_a_fresh_flag_adds_one_entry_with_the_account_and_the_words_to_blocks(fleet):
    fleet.baseline()
    assert fleet.tick()["blocks"] == [], "setup: nothing is stopped"
    set_flag(fleet, "ig1", timedelta(hours=2))
    st = fleet.tick()
    assert isinstance(st["blocks"], list)
    assert len(blocks_with(st, "ig1")) == 1, st["blocks"]
    assert len(st["blocks"]) == 1, f"only the flagged account is listed: {st['blocks']}"
    assert not st.get("errors"), st.get("errors")


def test_every_flagged_account_has_its_own_entry(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=2))
    set_flag(fleet, "ig2", timedelta(hours=3))
    st = fleet.tick()
    assert len(blocks_with(st, "ig1")) == 1 and len(blocks_with(st, "ig2")) == 1, st["blocks"]
    assert "ig2" not in json.dumps(blocks_with(st, "ig1")[0]) and "ig1" not in json.dumps(blocks_with(st, "ig2")[0])
    assert blocks_with(st, "yt1") == []


@pytest.mark.parametrize("age, listed", [(timedelta(hours=11, minutes=59), True), (timedelta(hours=12), False),
                                         (timedelta(hours=20), False)], ids=["11h59m", "12h", "20h"])
def test_the_entry_is_there_for_as_long_as_the_flag_is_younger_than_twelve_hours(fleet, age, listed):
    fleet.baseline()
    set_flag(fleet, "ig1", age)
    assert (len(blocks_with(fleet.tick(), "ig1")) == 1) is listed


def test_the_entry_goes_when_the_flag_is_removed_by_hand(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))
    assert blocks_with(fleet.tick(), "ig1"), "setup: listed"
    lift_by_hand(fleet, "ig1")
    st = fleet.tick()
    assert blocks_with(st, "ig1") == [] and st["blocks"] == []


def test_a_marketplace_stop_and_a_flag_are_both_listed(fleet):
    fleet.baseline()
    fleet.env.seed.event(MKT, NOW - timedelta(hours=2), "login_required", "page showed sign in links")
    set_flag(fleet, "ig1", timedelta(hours=1))
    st = fleet.tick()
    assert [e for e in st["blocks"] if e.get("account") == MKT], st["blocks"]
    assert len(blocks_with(st, "ig1")) == 1 and len(st["blocks"]) == 2, st["blocks"]


def test_the_status_does_not_change_the_flag(fleet):
    fleet.baseline()
    set_flag(fleet, "ig1", timedelta(hours=1))
    before = fleet.env.rows("SELECT key, value FROM kv WHERE key LIKE 'cr_connect_needed:%'")
    fleet.tick()
    fleet.tick()
    assert fleet.env.rows("SELECT key, value FROM kv WHERE key LIKE 'cr_connect_needed:%'") == before


# ================================================================================================================
# the loop with a real refusal (real headless Chrome against the fake site)
# ================================================================================================================
def field(rec: dict, name: str):
    """A field of a log record: at the top, or one level down in a dict value."""
    if name in rec:
        return rec[name]
    for v in rec.values():
        if isinstance(v, dict) and name in v:
            return v[name]
    return None


@pytest.fixture
def launches(monkeypatch):
    """Record every process the test starts; refuse the ones that would be a fixer or an agent. Chrome and the driver run."""
    real = subprocess.Popen
    seen: list[str] = []
    forbidden = ("claude", "codex", "gemini", "autoclip", "git", "pytest")

    def spy(args, *a, **k):
        argv = [str(x) for x in (args if isinstance(args, (list, tuple)) else [args])]
        seen.append(" ".join(argv)[:200])
        head = argv[0].rsplit("/", 1)[-1].lower() if argv else ""
        if any(head == f or head.startswith(f + " ") for f in forbidden):
            raise OSError(f"a test must not start {head}")
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", spy)
    return seen


def run_until_filed(run_stage, site, env, pids, passes: int = 3) -> None:
    for _ in range(passes):
        run_stage(site)
        if all(sub_state(env, p) and sub_state(env, p)[0][0] in (FINAL, "submitted") for p in pids):
            return


def state_of(env, pid) -> str:
    rows = sub_state(env, pid)
    assert rows, f"post {pid} has no submissions row (the refusal was not filed)"
    return rows[0][0]


def fixer_started(launches) -> list[str]:
    return [c for c in launches if any(w in c.rsplit("/", 1)[-1].lower().split(" ")[0] for w in ("claude", "codex", "gemini"))]


def test_the_owner_is_told_once_per_account_and_a_later_refusal_is_logged_quietly(env, make_post, run_stage):
    site = NotConnectedSite(match="instagram", mode="both")
    first, second, other = make_post("ig1"), make_post("ig1"), make_post("ig2")
    run_until_filed(run_stage, site, env, [first, second, other])

    for pid in (first, second, other):
        rows = sub_state(env, pid)
        assert len(rows) == 1 and rows[0][0] == FINAL and rows[0][1].startswith(PREFIX), (pid, rows)
    events = refusal_events(env)
    assert len(events) == 3, f"one event per refusal expected, got {events}"
    for ev in events:
        assert str(ev.get("level", "")).lower() == "warn", ev
        assert field(ev, "campaign_id") == "cr-1" and field(ev, "platform") == "instagram", ev
        assert field(ev, "notify_owner") in (True, False), ev
    by_account: dict[str, list] = {}
    for ev in events:
        by_account.setdefault(str(field(ev, "account_id")), []).append(ev)
    assert sorted(by_account) == ["ig1", "ig2"], by_account
    assert [field(e, "notify_owner") for e in by_account["ig1"]] == [True, False], "ig1: told once, then quiet"
    assert [field(e, "notify_owner") for e in by_account["ig2"]] == [True], "ig2 is another account and is told too"
    assert {str(field(e, "post_id")) for e in by_account["ig1"]} == {str(first), str(second)}
    assert {str(field(e, "post_id")) for e in by_account["ig2"]} == {str(other)}
    assert flag_of(env, "ig1") and flag_of(env, "ig2")
    assert EM_DASH not in json.dumps(events)


def test_a_refusal_after_an_old_flag_tells_the_owner_again_and_rewrites_the_time(env, make_post, run_stage):
    from autoclip import db

    old = utcnow() - timedelta(hours=13)
    db.kv_set(env.conn, FLAG_PREFIX + "ig1", json.dumps({"platform": "instagram", "text": "old text", "ts": iso(old)}))
    site = NotConnectedSite(match="instagram", mode="both")
    pid = make_post("ig1")
    run_stage(site)

    assert state_of(env, pid) == FINAL
    events = refusal_events(env)
    assert len(events) == 1 and field(events[0], "notify_owner") is True, events
    flag = flag_json(env, "ig1")
    assert parse_ts(flag["ts"]) > old + timedelta(hours=12), f"the flag still has its old time: {flag}"
    assert " ".join(flag["text"].split()) == " ".join(SENTENCE.split())


def test_a_refusal_while_a_young_flag_exists_is_logged_without_telling_the_owner(env, make_post, run_stage):
    from autoclip import db

    db.kv_set(env.conn, FLAG_PREFIX + "ig1", json.dumps({"platform": "instagram", "text": SENTENCE,
                                                         "ts": iso(utcnow() - timedelta(hours=2))}))
    site = NotConnectedSite(match="instagram", mode="both")
    pid = make_post("ig1")
    run_stage(site)

    assert state_of(env, pid) == FINAL
    events = refusal_events(env)
    assert len(events) == 1 and field(events[0], "notify_owner") is False, events
    assert flag_of(env, "ig1"), "the flag is still there"


def test_refusals_are_not_lane_failures_and_a_youtube_post_is_still_submitted_afterwards(env, make_post, run_stage, launches):
    from autoclip import selfheal as sh

    site = NotConnectedSite(match="instagram", mode="both")
    ig_posts = [make_post("ig1"), make_post("ig1"), make_post("ig2")]
    run_until_filed(run_stage, site, env, ig_posts)
    assert all(state_of(env, p) == FINAL for p in ig_posts), [sub_state(env, p) for p in ig_posts]
    assert len(refusal_events(env)) == 3, "setup: three Instagram refusals happened"

    # self-heal heard of none of it
    assert env.rows("SELECT COUNT(*) FROM fix_signatures") == [(0,)], env.rows("SELECT * FROM fix_signatures")
    assert env.rows("SELECT COUNT(*) FROM fix_bundles") == [(0,)]
    assert sh.lane_muted(env.conn, "submit:contentrewards") is None, "the Content Rewards submit lane was muted"
    assert fixer_started(launches) == [], launches
    needs = env.cfg.logs_dir / "needs-you.md"
    assert "identical failures" not in (needs.read_text(encoding="utf-8") if needs.exists() else "")

    # the YouTube post published afterwards is submitted in this or the next stage
    yt = make_post("yt1", "youtube", age_min=1)
    for _ in range(2):
        run_stage(site)
        if sub_state(env, yt) and state_of(env, yt) == "submitted":
            break
    assert sub_state(env, yt) and state_of(env, yt) == "submitted", \
        f"the YouTube post was not submitted after the Instagram refusals: {sub_state(env, yt)}"
    assert len(site.posts) == 1 and "youtube.com" in json.dumps(site.posts[0]["body"])
    assert flag_of(env, "yt1") is None, "a submitted YouTube post must not leave a flag"
    assert env.rows("SELECT COUNT(*) FROM fix_signatures") == [(0,)]


@pytest.mark.parametrize("age", [timedelta(hours=2), timedelta(hours=13)], ids=["young-flag", "old-flag"])
def test_a_submission_that_ends_submitted_deletes_the_flag_of_its_account_only(env, make_post, run_stage, age):
    from autoclip import db

    for account in ("ig1", "ig2"):
        db.kv_set(env.conn, FLAG_PREFIX + account,
                  json.dumps({"platform": "instagram", "text": SENTENCE, "ts": iso(utcnow() - age)}))
    site = NotConnectedSite(match=None)  # the site takes every clip
    pid = make_post("ig1")
    run_stage(site)

    assert state_of(env, pid) == "submitted", sub_state(env, pid)
    assert flag_of(env, "ig1") is None, "the flag of the account whose post was submitted must be gone"
    assert flag_of(env, "ig2"), "the flag of the other account stays"
    assert refusal_events(env) == []


def test_a_refused_post_never_deletes_its_own_flag_and_a_clean_submission_of_a_clean_account_sets_none(env, make_post, run_stage):
    site = NotConnectedSite(match="instagram", mode="both")
    refused = make_post("ig1")
    run_stage(site)
    assert state_of(env, refused) == FINAL and flag_of(env, "ig1")
    yt = make_post("yt1", "youtube")
    run_stage(site)
    assert state_of(env, yt) == "submitted"
    assert flag_of(env, "ig1"), "a submission of another account must not clear this account's flag"
    assert flag_of(env, "yt1") is None
