"""PAC clause checks that hold other inputs constant or supply a passing control.

The intake suite covers required arguments, normalization, numeric validity,
exit codes, canonical identity, atomic updates, and prohibited topics. Here we
also pair unchanged acceptance with title, brief, document, rate, budget and
footage edits, and compare account holds with competing verdicts.

The provenance suite covers document closure and refused edits, absent scans,
owner ending and work ranking. Here we also check document order, replacement,
redirects, duplicate footage, the exact expiry boundary, and known versus
unknown balance and forecast inputs.

The review suite covers local join, per-clip approval and publish, public
recovery, manual hand-in, persistent review cards and earnings. Here we also
check state at join, ordinary review gates, stale and cross-clip revisions,
first comments, pacing, competing posts, conflicts, and verified rows with
no usable URL.
"""

from datetime import timedelta
import json
import sys
from types import SimpleNamespace

import pytest

from autoclip import appdata, approvals, cli, config, db, loop, profit
from conftest import make_campaign
from loopclock import FakeClock
from test_pasted_campaign_intake import (
    RULES, TITLE, URL, add_args, app, pasted_campaign_test_home, refused, saved,
)
from test_pasted_campaign_provenance_liveness import DOC, NOW, document, public_footage_metadata
from test_pasted_campaign_review_handin import (
    ACCOUNT, CID, POST_URL, approve, cards, join, paste, ready_clip, world,
)

USES_MEMBER_RULES = True
SCRIPTS_CAMPAIGN_STATUS = True
FAIR_TRAP = "On Instagram the minimum engagement rate is 1%."
BRANDED = f"{RULES} Your account must be branded around StudioCraft."
VIDEO = "https://cdn.example.test/studio/interview.mp4"
SECOND_VIDEO = "https://cdn.example.test/studio/second.mp4"


def empty_home(make_env):
    env = make_env([ACCOUNT])
    (env.home / "accounts.yaml").write_text("accounts: []\n")
    env.cfg = config.load(env.home)
    assert not env.cfg.active_accounts()
    return env


@pytest.mark.parametrize(("change", "holds"), [
    ("same", False), ("rate", False), ("budget", False), ("footage", False),
    ("title", True), ("brief", True), ("document", True),
])
def test_PAC2_acceptance_depends_only_on_title_and_rule_text(make_env, change, holds):
    env = make_env()
    original_rules = f"{RULES} Full requirements: {DOC}"
    original_doc = f"{FAIR_TRAP} Use readable captions."
    kwargs = {"rules": original_rules, "extra": document(DOC, original_doc)}
    first = app(env, *add_args(**kwargs))
    assert first["status"] == "held" and "unfair" in first["reason"].lower()
    assert app(env, "campaign-set", "--id", CID, "--action", "work")["ok"]
    join(env)
    if change == "rate":
        kwargs["cpm"] = "6.25"
    if change == "budget":
        kwargs["extra"] += ("--budget-left", "19")
    if change == "footage":
        kwargs["extra"] += ("--footage", VIDEO)
    if change == "title":
        kwargs["title"] = "Studio Craft Season Two"
    if change == "brief":
        kwargs["rules"] += " Frame the speaker in portrait."
    if change == "document":
        kwargs["extra"] = document(DOC, f"{FAIR_TRAP} Add a title card for context.")
    updated = app(env, *add_args(**kwargs))
    assert updated["updated"] is True
    assert updated["status"] == ("held" if holds else "added"), updated
    if holds:
        assert "unfair" in updated["reason"].lower()
    else:
        assert updated["reason"] is None
    assert env.rows("SELECT id, status FROM campaigns") == [(CID, "joined")]


@pytest.mark.parametrize(("accounts", "holds"), [
    (("fail", "pass"), False), (("pass", "fail"), False), (("fail", "fail"), True),
    (("inactive-pass", "fail"), True), (("wrong-platform-pass", "fail"), True),
    (("wrong-platform-pass",), True), ((), False),
], ids=["fail-then-pass", "pass-then-fail", "all-fail", "ignore-inactive",
        "ignore-wrong-platform", "no-eligible-platform", "no-active"])
def test_PAC3_account_hold_requires_every_eligible_account_to_fail(make_env, accounts, holds):
    configured = []
    for index, state in enumerate(accounts):
        configured.append({
            **ACCOUNT, "id": f"account{index}",
            "handle": f"studiocraft{index}" if state.endswith("pass") else f"random{index}",
            "active": state != "inactive-pass",
            "platform": "youtube" if state == "wrong-platform-pass" else "instagram",
        })
    env = make_env(configured) if configured else empty_home(make_env)
    result = app(env, *add_args(rules=BRANDED))
    assert result["status"] == ("held" if holds else "added"), result
    if accounts == ("wrong-platform-pass",):
        assert "score" in result["reason"].lower(), result
    elif holds:
        assert "brand" in result["reason"].lower(), result
    else:
        assert result["reason"] is None


@pytest.mark.parametrize("expected", ["topic", "lifecycle", "shared", "cpm", "footage", "account"])
def test_PAC3_reason_precedence_with_competing_blocks(make_env, expected):
    env = make_env([ACCOUNT])
    order = ["topic", "lifecycle", "shared", "cpm", "footage", "account"]
    blockers = order[order.index(expected):]
    rules = BRANDED
    extra = []
    if "topic" in blockers:
        rules += " Promote online casino gambling and encourage sports betting."
    if "lifecycle" in blockers:
        extra += ["--budget-left", "0"]
    if "shared" in blockers:
        rules += f" Full rules: {DOC}"
    if "footage" in blockers:
        extra += ["--footage", URL]
    result = app(env, *add_args(rules=rules, cpm=None if "cpm" in blockers else "5", extra=extra))
    if expected == "topic":
        refused(result)
        assert env.rows("SELECT id FROM campaigns") == []
        return
    assert result["status"] == "held", result
    reason = result["reason"].lower()
    terms = {
        "lifecycle": ("budget",), "shared": (DOC.lower(),), "cpm": ("pay", "1,000"),
        "footage": ("footage",), "account": ("brand",),
    }
    assert all(term in reason for term in terms[expected]), result


def test_PAC4_keep_unique_good_footage_in_mixed_update(make_env, guards):
    env = make_env()
    bad = "https://twitch.tv/not-a/video-page"
    assert app(env, *add_args())["status"] == "added"
    assert saved(env, CID)["source_footage_urls"] == []
    mixed = app(env, *add_args(extra=("--footage", VIDEO, "--footage", bad, "--footage", VIDEO,
                                        "--footage", URL, "--footage", SECOND_VIDEO)))
    assert mixed.get("status") == "held" and mixed.get("updated") is True, mixed
    assert "twitch" in mixed["reason"].lower()
    assert saved(env, CID)["source_footage_urls"] == [VIDEO, SECOND_VIDEO]
    clean = app(env, *add_args(extra=("--footage", SECOND_VIDEO, "--footage", SECOND_VIDEO)))
    assert clean["status"] == "added" and clean["updated"] is True
    assert saved(env, CID)["source_footage_urls"] == [SECOND_VIDEO]
    assert not guards.net


@pytest.mark.parametrize("metadata_field", ["webpage_url", "url"])
def test_PAC4_metadata_resolving_to_marketplace_cannot_be_footage(make_env, monkeypatch, guards,
                                                                  metadata_field):
    env = make_env()

    class PublicMetadata:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, link, *, download):
            assert link == "https://youtu.be/AbCdef12345"
            assert download is False
            return {"title": "Redirected video", metadata_field: URL}

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=PublicMetadata))
    result = app(env, *add_args(extra=("--footage", "https://youtu.be/AbCdef12345")))
    assert result["status"] == "held" and result["reason"], result
    assert saved(env, CID)["source_footage_urls"] == []
    assert not guards.net


@pytest.mark.parametrize(("balance", "seconds", "status"), [
    (None, None, "added"), ("0.00", None, "held"), ("0.01", None, "added"),
    (None, -1, "held"), (None, 0, "held"), (None, 1, "added"),
])
def test_PAC5_end_boundary_and_published_balance(make_env, monkeypatch, balance, seconds, status):
    FakeClock(NOW).install(monkeypatch)
    env = make_env()
    extra = []
    if balance is not None:
        extra += ["--budget-left", balance]
    if seconds is not None:
        extra += ["--end-date", (NOW + timedelta(seconds=seconds)).isoformat()]
    result = app(env, *add_args(extra=extra))
    assert result.get("status") == status, result
    snapshot = appdata.preview(env.cfg.db_path, env.home, now=NOW)
    assert not snapshot["errors"], snapshot["errors"]
    data = saved(env, CID)
    assert data["min_views"] is None
    if status == "added":
        row = next(row for row in snapshot["campaigns"] if row["title"] == TITLE)
        assert row["budget_left"] == (None if balance is None else float(balance))
        assert row["min_views"] is None


def test_PAC5_ordinary_campaign_cannot_be_ended_using_pasted_command(make_env):
    env = make_env()
    db.save_campaign(env.conn, make_campaign(id="ordinary-episode"), status="joined")
    refused(app(env, "campaign-end", "--id", "ordinary-episode"))
    assert env.rows("SELECT id, status FROM campaigns") == [("ordinary-episode", "joined")]


@pytest.mark.parametrize("blocked", ["held", "ended", "paused"])
def test_PAC6_join_checks_the_current_campaign_state(world, blocked, guards, browser):
    env, _, _, _ = world
    if blocked == "held":
        assert app(env, *add_args(cpm=None))["status"] == "held"
    else:
        paste(env)
    if blocked == "ended":
        assert app(env, "campaign-end", "--id", CID)["status"] == "ended"
    if blocked == "paused":
        db.set_paused_flag(env.conn, CID, "Paused by the owner", now=NOW)
    refused(app(env, "campaign-joined", "--id", CID), "cannot_join")
    assert env.rows("SELECT id FROM campaigns WHERE status='joined'") == []
    assert not guards.net and not browser.touched


@pytest.mark.parametrize("fault", ["desktop", "revision", "other-clip"])
def test_PAC6_approval_requires_desktop_and_the_requested_clip_revision(world, monkeypatch, fault):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    first, _ = ready_clip(env, 1)
    second, _ = ready_clip(env, 2)
    original = cards(env)
    if fault == "desktop":
        monkeypatch.setattr(approvals, "desktop_mark", lambda: False)
    if fault == "revision":
        changed = app(env, "caption-set", "--id", first, "--title", original[first]["title"],
                      "--caption", "A revised studio caption #ad")
        assert changed["ok"]
    other = second if fault == "other-clip" else first
    assert approve(env, other, original[first])["ok"] is False
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert uploaded == []
    assert env.rows("SELECT clip_id FROM clip_reviews WHERE state='approved'") == []


@pytest.mark.parametrize("matching", ["public", "unverified", "another-campaign"])
def test_PAC7_hand_in_targets_the_reviewed_accounts_verified_post(world, matching):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, _ = ready_clip(env, 1)
    assert cid in cards(env)
    wrong_url = "https://www.instagram.com/reel/OTHER12345/"
    posts = {}
    for account, url, verified in [
        ("studio", POST_URL, matching != "unverified"),
        ("another", wrong_url, True),
    ]:
        posts[account] = env.conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,"
            "verified_public,posted_at) VALUES(?,?,'instagram',?,'published',?,?,?)",
            (cid, account, account, url, verified, (NOW + timedelta(seconds=len(posts))).isoformat()),
        ).lastrowid
    env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    if matching == "another-campaign":
        db.save_campaign(env.conn, make_campaign(id="other-studio"), status="joined")
        db.insert_submission(env.conn, post_id=posts["studio"], campaign_id="other-studio",
                             status="submitted", marketplace_ref="other-studio-receipt",
                             submitted_at=NOW.isoformat())
    env.conn.commit()
    for _ in range(2):
        answer = app(env, "campaign-handed-in", "--id", cid)
        if matching == "public":
            assert answer == {"ok": True, "id": cid, "state": "handed_in", "post_url": POST_URL}
        else:
            refused(answer)
    rows = env.rows("SELECT post_id, campaign_id FROM submissions")
    assert rows == {
        "public": [(posts["studio"], CID)],
        "unverified": [],
        "another-campaign": [(posts["studio"], "other-studio")],
    }[matching]
    assert uploaded == []


def test_PAC1_footage_option_accepts_multiple_urls(make_env):
    env = make_env()
    out = app(env, *add_args(extra=("--footage", VIDEO, SECOND_VIDEO)))
    assert out.get("status") == "added", out
    assert saved(env, CID)["source_footage_urls"] == [VIDEO, SECOND_VIDEO]


@pytest.mark.parametrize(("rule_length", "held"), [(19, True), (20, False), (21, False)])
def test_PAC3_rules_length_threshold_counts_stripped_text(make_env, rule_length, held):
    env = make_env()
    rules = " " + "Pick a good clip here"[:rule_length] + "  "
    result = app(env, *add_args(rules=rules))
    assert result["status"] == ("held" if held else "added"), result


def test_PAC4_replacement_removes_omitted_document_text(make_env):
    env = make_env()
    brief = f"{RULES} Full rules: {DOC}"
    before = app(env, *add_args(rules=brief, extra=document(DOC, RULES)))
    assert before["status"] == "added"
    after = app(env, *add_args(rules=brief))
    assert after["updated"] is True and after["status"] == "held", after
    assert DOC in after["reason"]
    refused(app(env, "campaign-joined", "--id", CID), "cannot_join")


def test_PAC5_held_campaign_does_not_take_a_work_slot(make_env, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    env = make_env()
    assert app(env, *add_args(cpm=None, extra=("--footage", VIDEO)))["status"] == "held"
    assert CID not in [c.id for _, _, c in loop.work_order(env.conn, env.cfg, now=NOW,
                                                          no_account_filter=True)]


def test_PAC1_optional_terms_unknown_then_explicit_zero_floor_and_zoned_time(make_env, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    env = make_env()
    assert app(env, *add_args())["status"] == "added"
    data = saved(env, CID)
    assert all(data[key] is None for key in (
        "min_views", "max_payout_per_clip", "ends_at", "budget_left_usd"))
    update = app(env, *add_args(extra=("--min-views", "0", "--end-date", "2026-12-01T17:30:01+05:30")))
    assert update["status"] == "added" and update["updated"] is True
    assert saved(env, CID)["min_views"] == 0
    join(env)


def test_PAC4_first_unread_document_follows_brief_then_footage_order(make_env, guards):
    env = make_env()
    second = "https://docs.google.com/document/d/SecondStudioRules/edit"
    third = "https://docs.google.com/document/d/ThirdStudioRules/edit"
    brief = f"{RULES} Please read {DOC} and {second}"
    footage = ("--footage", third)
    supplied = ()
    for link in (DOC, second, third):
        result = app(env, *add_args(rules=brief, extra=(*footage, *supplied)))
        assert result["status"] == "held" and link in result["reason"], result
        supplied += document(link, "Keep the host's explanation intact.")
    assert app(env, *add_args(rules=brief, extra=(*footage, *supplied)))["status"] == "added"
    assert not guards.net


@pytest.mark.parametrize("rule", [
    "Comment the episode name + like your own comment: Studio Craft",
    "You must post the first comment on every clip.",
])
def test_PAC6_first_comment_requirement_uses_manual_review(world, rule):
    env, _, uploaded, _ = world
    paste(env, rules=f"{RULES} {rule}")
    join(env)
    cid, video = ready_clip(env, 1)
    card = cards(env)[cid]
    assert approve(env, cid, card)["ok"] is False
    manual = app(env, "review-manual-post", "--id", cid, "--revision", card["revision"])
    assert manual["ok"] and manual["video"] == str(video), manual
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert uploaded == []


def test_PAC1_cli_add_accepts_all_optional_terms_together(make_env, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    env = make_env()
    canonical = "https://tryshoot.com/campaigns/editing?ref=host"
    args = add_args(
        source=" Try-Shoot. ", url=" https://www.TryShoot.com/campaigns/editing/?ref=host#rules ",
        title=f" {TITLE} ", platforms=("YouTube,INSTAGRAM", "instagram", "TIKTOK"),
        rules=f"{RULES} Full rules: {DOC}", cpm="7.25",
        extra=("--min-views", "1500", "--cap-per-post", "100", "--budget-left", "225",
               "--end-date", "2026-12-23", "--footage", VIDEO, *document(DOC, RULES)),
    )
    assert cli.main(args) == 0
    row = env.conn.execute("SELECT id, url, json FROM campaigns").fetchone()
    assert row["url"] == canonical
    data = json.loads(row["json"])
    assert data["title"] == TITLE
    assert data["platforms"] == ["youtube", "instagram", "tiktok"]
    assert data["cpm_by_platform"] == dict.fromkeys(data["platforms"], 7.25)
    assert data["min_views"] == 1500
    assert data["max_payout_per_clip"] == 100
    assert data["budget_left_usd"] == 225
    assert data["source_footage_urls"] == [VIDEO]
    assert app(env, "campaign-joined", "--id", row["id"])["status"] == "joined"


@pytest.mark.parametrize(("rules", "reason"), [
    ("You agree to indemnify the brand for any breach.", "legal"),
    ("Post on a dedicated account.", "account"),
    ("Mandatory 50% US audience.", "unfair"),
])
def test_PAC3_shared_rule_blocks_take_precedence_over_missing_rate(make_env, rules, reason):
    env = make_env()
    out = app(env, *add_args(rules=f"{RULES} {rules}", cpm=None))
    assert out["status"] == "held" and reason in out["reason"].lower(), out
    assert saved(env, CID)["brief_text"] == f"{RULES} {rules}"


@pytest.mark.parametrize("unfit", ["unjoined", "file-missing", "no-originality", "account-platform"])
def test_PAC6_review_offers_only_clips_that_pass_normal_checks(world, unfit):
    env, _, uploaded, _ = world
    paste(env)
    if unfit != "unjoined":
        join(env)
    cid, path = ready_clip(env, 1)
    if unfit == "file-missing":
        path.unlink()
    if unfit == "no-originality":
        payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
        payload["originality"] = []
        env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
        env.conn.commit()
    if unfit == "account-platform":
        update = app(env, *add_args(platforms=("youtube",)))
        assert update["ok"] and update["updated"], update
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert cid not in cards(env)
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []


@pytest.mark.parametrize("url", ["", None])
def test_PAC7_verified_flag_alone_does_not_make_a_public_hand_in_link(world, url):
    env, _, _, _ = world
    paste(env)
    join(env)
    cid, _ = ready_clip(env, 1)
    assert cid in cards(env)
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,"
        "verified_public,posted_at) VALUES(?,'studio','instagram','no-link','published',?,1,?)",
        (cid, url, NOW.isoformat()),
    )
    env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    env.conn.commit()
    refused(app(env, "campaign-handed-in", "--id", cid))
    card = cards(env).get(cid)
    if card:
        assert not card["hand_in_required"] and not card["handed_in"]
    assert env.rows("SELECT id FROM submissions") == []


def test_PAC6_approval_does_not_bypass_post_spacing(world):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    first, first_path = ready_clip(env, 1)
    second, _ = ready_clip(env, 2)
    initial = cards(env)
    assert approve(env, first, initial[first]) == {"ok": True, "state": "approved"}
    assert approve(env, second, initial[second]) == {"ok": True, "state": "approved"}
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert [path for path, _ in uploaded] == [first_path]
    loop.post_stage(env.conn, env.cfg, now=NOW + timedelta(seconds=1))
    assert [path for path, _ in uploaded] == [first_path]
    assert env.rows("SELECT clip_id, status FROM posts") == [(first, "published")]


@pytest.mark.parametrize(("term", "extra", "rate"), [
    ("rate", (), "11"),
    ("floor", ("--min-views", "50000"), "5.50"),
    ("cap", ("--cap-per-post", "0.10"), "5.50"),
    ("balance", ("--budget-left", "0.01"), "5.50"),
    ("end", ("--end-date", "2026-12-01T12:01:00+00:00"), "5.50"),
])
def test_PAC5_fit_uses_recorded_terms_instead_of_priors(make_env, monkeypatch, term, extra, rate):
    FakeClock(NOW).install(monkeypatch)

    def expected_pay(home_name, terms, cpm):
        env = make_env([ACCOUNT], home_name=home_name)
        result = app(env, *add_args(cpm=cpm, extra=terms))
        assert result["status"] == "added", result
        refreshed = profit.update(env.conn, env.cfg, NOW)
        assert refreshed["active"], refreshed
        score = next(r for r in profit.scores(env.conn, env.cfg, NOW) if r["campaign_id"] == CID)
        return score, saved(env, CID)

    baseline, original = expected_pay("rate-only", (), "5.50")
    changed, _ = expected_pay("one-more-term", extra, rate)
    assert baseline["usd"] > 0
    assert all(original[name] is None for name in (
        "min_views", "max_payout_per_clip", "budget_left_usd", "ends_at"))
    if term == "rate":
        assert changed["usd"] == pytest.approx(2 * baseline["usd"], abs=0.00015)
    else:
        assert 0 <= changed["usd"] < baseline["usd"]
    if term == "floor":
        assert changed["need"] == 50000
    if term in ("balance", "cap"):
        assert changed["usd"] <= float(extra[1])


def test_source_add_refuses_marketplace_redirect_for_clipster(
    make_env, monkeypatch, guards, public_footage_metadata
):
    env = make_env()
    campaign = make_campaign(id="clipster-studio", source="clipster",
                             url="https://clipster.gg/campaigns/studio", source_footage_urls=[])
    db.save_campaign(env.conn, campaign, status="joined")
    before = {p.name: p.read_bytes() for p in env.home.glob("*.yaml")}
    video = "https://youtu.be/AbCdef12345"
    extractor = sys.modules["yt_dlp"].YoutubeDL
    ordinary_metadata = extractor.extract_info
    reads = []

    def redirected_metadata(self, link, *, download):
        reads.append((link, download))
        return {**ordinary_metadata(self, link, download=download), "webpage_url": URL}

    monkeypatch.setattr(extractor, "extract_info", redirected_metadata)
    result = app(env, "source-add", "--campaign-id", campaign.id, "--url", video)
    assert reads == [(video, False)]
    assert result["ok"] is False and result["error"], result
    assert {p.name: p.read_bytes() for p in env.home.glob("*.yaml")} == before
    assert saved(env, campaign.id)["source_footage_urls"] == []
    assert env.rows("SELECT path FROM sources") == []
    assert not guards.net


def test_PAC6_optional_first_comment_remains_eligible_for_auto_post(world):
    env, _, uploaded, _ = world
    paste(env, rules=f"{RULES} Feel free to comment first.")
    join(env)
    cid, video = ready_clip(env, 1)
    card = cards(env)[cid]
    assert card["manual"] is False
    assert approve(env, cid, card) == {"ok": True, "state": "approved"}
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert [path for path, _ in uploaded] == [video]
