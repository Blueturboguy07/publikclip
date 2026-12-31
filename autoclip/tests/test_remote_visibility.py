"""The remote status says why nothing posts: post_plan, campaigns, recent_posts (spec-why.md).

Written from the spec and the public contract only (autoclip.remote.tick, autoclip.remote.format_status,
autoclip.loop.post_stage, autoclip.db). Nothing here reads the implementation.

What the spec fixes, and how each part is checked:
  * post_plan: one entry per configured account in config order. "would_post" names the clip and campaign the real
    post stage would pick; "skip" carries the SAME reason the real post stage gives for that account alone. The
    oracle is the real `loop.post_stage(..., account_id=..., dry_run=True)` run on the same database, so a reason
    is never compared with a string we made up (except the wordings the spec itself quotes: "no eligible clip",
    "PAUSE file present", "self-heal lane muted", and "inactive").
  * read only: the clips table (and every other table the tick has no business changing) is identical before and
    after, a second tick gives the same plan, a clip the REAL post stage marks excluded (a near duplicate of a clip
    that already went out) is left alone by the tick, and no browser, socket or subprocess is touched.
  * campaigns (spec Amendment 1): worked campaigns of any status first (a clip or a post of any status), then the
    live ones, at most 40, worked never cut for unworked. The live set is the set the post stage draws from (found
    by asking the real post stage which campaign statuses it
    draws from), ordered by title, counts, the live required-sound flag, requirements cut to 600, at most 40.
  * recent_posts: newest first, 15, submission join, "none", cuts to 200.
  * guard: one section failing leaves [] and an errors entry, the rest of the status is intact.
  * format_status: the three new sections after the "clips:" line, and an older status formats as before.

Assumptions made where the spec is open are marked ASSUMPTION in the test that makes them.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopkit import _patch_everywhere, neutralize_stages, pick_campaign, seed_ready_clip, utcnow
from nichekit import BOTH, GAMING_NICHE, campaign as niche_campaign, ready_clip as niche_ready_clip
from selfimprovekit import insert_signature
from test_remote import LEAK_BEARER, LEAK_CSRF, LEAK_SESSION, LEAKS, NOW, Desk, dump

EM_DASH = chr(0x2014)
KEYS = ("post_plan", "campaigns", "recent_posts")
PLAN_KEYS = {"account", "platform", "active", "action", "reason", "clip", "campaign",
             "next_slot_at", "clip_title"}  # AD11, AD16
# the added report keys (spec-rules.md B1, B5, B6, C5; spec-cl2.md 6.1; ROUND-SPEC.md R6): payout terms, rule links, member rules, source and rejects per campaign
CAMPAIGN_KEYS = {"id", "title", "niche", "status", "platforms", "requires_sound", "ready", "posted", "posts",
                 "requirements", "blocked", "warnings", "min_views", "cpm", "max_payout", "rule_links", "member_rules",
                 "source", "rejects",
                 "key", "paused", "paused_why", "closed", "gated_why", "market_id", "need", "url", "budget_total",
                 "budget_spent", "ends_at",  # AD6, AD12
                 "budget_read_at",  # AD23
                 "profit",  # AD29
                 "min_engagement_pct"}  # AP12
POST_KEYS = {"id", "account", "platform", "campaign", "status", "url", "posted_at", "error", "submission",
             "submission_ref", "views", "views_at", "est_usd", "paid_usd", "min_views"}
# AD5, AD6, AD8: what each recent post gained for the desktop app. These are null when not known, so not "text keys".
APP_POST_KEYS = {"net_usd", "market_status", "rejection_note", "warmup", "need", "campaign_key", "est_payable_usd",
                 "unpaid",  # AD21
                 "pay_reason"}  # AD30
PAY_REASON_KEYS = {"code", "text", "have", "need", "also"}
PAY_REASON_CODES = {
    "paid", "rejected", "not_handed_in", "below_min_views",
    "low_engagement", "waiting_review", "approved_waiting_payout", "unknown",
}
POST_TEXT_KEYS = POST_KEYS - {"id", "views", "views_at", "est_usd", "paid_usd", "min_views"}  # the string valued fields
POST_KEYS = POST_KEYS | APP_POST_KEYS
OLD_STATUS_ONLY = ("earnings", "sources")  # a status written by an older PC has none of the added top level keys
MUSIC_NICHE = "podcasts"  # what the default test fleet calls its podcast lane (see conftest.DEFAULT_ACCOUNTS)
FLEET_ORDER = ["ig1", "yt1", "ig_g", "ig_off"]
NOT_READY_CLIP_STATUSES = ["posted", "excluded", "failed", "blocked", "new"]
NOT_PUBLISHED_POST_STATUSES = ["unknown", "pending", "lost", "failed_safe", "failed", "blocked", "posting",
                               "pending_verify"]
BLOCKING_STATUSES = ["published", "unknown", "pending", "lost"]  # rows that use a clip up on a platform


# ----------------------------------------------------------------------------------------------------------------
# the world
# ----------------------------------------------------------------------------------------------------------------
class World:
    """A fleet of four accounts: ig1 and yt1 (podcasts), ig_g (gaming), ig_off (podcasts, switched off)."""

    def __init__(self, env, desk, tmp_path) -> None:
        self.env, self.desk, self.tmp = env, desk, tmp_path
        self.n = 0

    # -- the call under test
    def tick(self, now=NOW, **over) -> dict:
        return self.desk.tick(now=now, **over)

    # -- the oracle: the real post stage, asked about one account, changing nothing
    def stage(self, account: str, now=NOW) -> dict:
        from autoclip import loop

        out = loop.post_stage(self.env.conn, self.env.cfg, now=now, account_id=account, dry_run=True)
        assert out, f"post_stage gave nothing for {account}"
        return out[0]

    # -- seeding
    def podcast(self, cid: str, title: str, status: str = "picked", brief: str | None = None, **over):
        kw = dict(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=title, platforms=list(BOTH),
                  cpm_by_platform={p: 3.0 for p in BOTH})
        if brief is not None:
            kw["brief_text"] = brief
        kw.update(over)
        c = make_campaign(**kw)
        pick_campaign(self.env, c, status=status)
        return c

    def clip(self, cid: str, name: str, score: float = 80.0, platform: str = "instagram", phash: str | None = None,
             size: int = 2048) -> int:
        path = self.tmp / f"{cid}-{name}-{platform}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * size)
        clip_id = seed_ready_clip(self.env, campaign_id=cid, path=path, platform=platform)
        payload = json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
        payload.update(score=float(score), phash=phash or f"ph-{cid}-{name}-{platform}")
        self.env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
        self.env.conn.commit()
        return clip_id

    def clips_for_both(self, cid: str, name: str, score: float = 80.0) -> dict[str, int]:
        return {p: self.clip(cid, name, score, platform=p) for p in BOTH}

    def baseline(self):
        """One live podcast campaign with a ready clip for each platform: ig1 and yt1 can post."""
        c = self.podcast("cr-base", "Podcast Alpha")
        return c, self.clips_for_both("cr-base", "a")

    def published(self, account: str, when, campaign_id: str, platform: str = "instagram", **kw) -> int:
        pid = self.env.seed.post(account, when, platform=platform, campaign_id=campaign_id, **kw)
        self.env.conn.execute("UPDATE clips SET status='posted' WHERE id=(SELECT clip_id FROM posts WHERE id=?)", (pid,))
        self.env.conn.commit()
        return pid

    # -- snapshots
    def table(self, name: str) -> list[tuple]:
        return self.env.rows(f"SELECT * FROM {name} ORDER BY 1")

    def snapshot(self) -> dict:
        """Everything a tick has no business changing. kv is limited to the keys the post stage and the loop own."""
        tables = ("clips", "posts", "submissions", "campaigns", "sources", "account_events")
        snap = {t: self.table(t) for t in tables}
        snap["kv"] = self.env.rows(
            "SELECT key, value FROM kv WHERE key LIKE 'requires_sound:%' OR key LIKE 'retry_after:%' "
            "OR key LIKE 'cooldown:%' OR key LIKE 'consec_fail:%' OR key LIKE 'post_attempts:%' OR key LIKE 'fail:%' "
            "ORDER BY key")
        return snap


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public):
    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig_g", "platform": "instagram", "niche": GAMING_NICHE, "created_at": created},
        {"id": "ig_off", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created, "active": False},
    ]
    env = make_env(accounts)
    neutralize_stages(monkeypatch)
    return World(env, Desk(env, tmp_path, monkeypatch), tmp_path)


def plan_of(status: dict) -> dict:
    return {e["account"]: e for e in status["post_plan"]}


def strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from strings(v)


def errors_of(status: dict) -> list:
    errs = status.get("errors")
    return [e for e in (errs if isinstance(errs, list) else ([errs] if errs else [])) if e]


# ================================================================================================================
# setup sanity: the world works and the existing status is there
# ================================================================================================================
def test_setup_the_existing_status_keys_are_present_in_a_tick_of_this_world(world):
    world.baseline()
    st = world.tick()
    for key in ("errors", "schema"):
        assert key in st, f"existing status key {key!r} missing: {sorted(st)}"
    assert st["schema"] == 1, "the spec keeps schema at 1"
    assert errors_of(st) == [], f"a healthy tick reports no errors: {st.get('errors')}"


def test_setup_the_real_post_stage_can_post_for_ig1_and_yt1_in_this_world(world):
    world.baseline()
    assert world.stage("ig1")["action"] == "would_post"
    assert world.stage("yt1")["action"] == "would_post"


# ================================================================================================================
# post_plan
# ================================================================================================================
def test_the_plan_has_one_entry_per_configured_account_in_config_order(world):
    world.baseline()
    plan = world.tick()["post_plan"]
    assert isinstance(plan, list)
    assert [e["account"] for e in plan] == [a.id for a in world.env.cfg.accounts] == FLEET_ORDER


def test_every_plan_entry_has_exactly_the_documented_fields_and_types(world):
    world.baseline()
    for e in world.tick()["post_plan"]:
        assert set(e) == PLAN_KEYS, e
        assert isinstance(e["active"], bool) and e["action"] in ("would_post", "skip")
        assert isinstance(e["account"], str) and isinstance(e["platform"], str)
        assert isinstance(e["reason"], str) and isinstance(e["campaign"], str)
        assert e["next_slot_at"] is None or isinstance(e["next_slot_at"], str)
        assert e["clip_title"] is None or isinstance(e["clip_title"], str)


def test_the_platform_of_each_entry_is_the_accounts_platform(world):
    world.baseline()
    got = {e["account"]: e["platform"] for e in world.tick()["post_plan"]}
    assert got == {"ig1": "instagram", "yt1": "youtube", "ig_g": "instagram", "ig_off": "instagram"}


def test_a_ready_account_would_post_and_names_the_clip_and_campaign_the_post_stage_picks(world):
    _c, clips = world.baseline()
    plan = plan_of(world.tick())
    for account, platform in (("ig1", "instagram"), ("yt1", "youtube")):
        e = plan[account]
        assert e["active"] is True and e["action"] == "would_post", e
        assert e["reason"] == ""
        assert e["campaign"] == "Podcast Alpha"
        assert str(e["clip"]) == str(world.stage(account)["clip"])
        assert str(e["clip"]) == str(clips[platform]), "each platform gets its own clip"


def test_the_clip_named_is_the_one_the_post_stage_ranks_first_not_just_any_ready_clip(world):
    world.podcast("cr-base", "Podcast Alpha")
    world.clip("cr-base", "weak", 40.0)
    best = world.clip("cr-base", "best", 95.0)
    world.clip("cr-base", "middle", 70.0)
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(best) == str(world.stage("ig1")["clip"])


def test_the_campaign_named_is_the_title_of_the_campaign_the_clip_belongs_to(world):
    world.podcast("cr-low", "Podcast Lower", score=10.0)
    world.podcast("cr-high", "Podcast Higher", score=90.0)
    world.clip("cr-low", "a", 50.0)
    hi = world.clip("cr-high", "a", 99.0)
    e = plan_of(world.tick())["ig1"]
    assert str(e["clip"]) == str(hi) and e["campaign"] == "Podcast Higher"


def test_a_clip_of_a_campaign_that_needs_sound_is_planned_after_a_clip_of_one_that_does_not(world):
    from autoclip import db

    world.podcast("cr-flag", "Podcast Flagged", score=90.0)
    world.podcast("cr-free", "Podcast Free", score=40.0)
    world.clip("cr-flag", "a", 95.0)
    free = world.clip("cr-free", "a", 60.0)
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(NOW - timedelta(hours=2)))
    e = plan_of(world.tick())["ig1"]
    assert str(e["clip"]) == str(free) == str(world.stage("ig1")["clip"]) and e["campaign"] == "Podcast Free"


def test_an_inactive_account_is_listed_inactive_and_skips_with_a_reason_that_says_so(world):
    world.baseline()
    e = plan_of(world.tick())["ig_off"]
    assert e["active"] is False and e["action"] == "skip"
    assert "inactive" in e["reason"].lower(), e["reason"]
    assert e["clip"] == "" and e["campaign"] == ""


def test_the_active_flag_is_true_for_the_other_accounts(world):
    world.baseline()
    plan = plan_of(world.tick())
    assert [plan[a]["active"] for a in ("ig1", "yt1", "ig_g")] == [True, True, True]


def test_a_skipped_entry_has_no_clip_and_no_campaign_and_a_reason(world):
    world.baseline()
    for e in world.tick()["post_plan"]:
        if e["action"] == "skip":
            assert e["clip"] == "" and e["campaign"] == "" and e["reason"].strip(), e


def test_no_clips_at_all_every_active_account_skips_with_no_eligible_clip(world):
    world.podcast("cr-base", "Podcast Alpha")  # a live campaign, but no clip made yet
    plan = plan_of(world.tick())
    for account in ("ig1", "yt1", "ig_g"):
        assert plan[account]["action"] == "skip" and "no eligible clip" in plan[account]["reason"], plan[account]
        assert plan[account]["reason"] == world.stage(account)["reason"]


def test_a_clip_of_a_campaign_the_post_stage_does_not_draw_from_does_not_count(world):
    world.podcast("cr-new", "Podcast Not Live", status="new")
    world.clips_for_both("cr-new", "a")
    plan = plan_of(world.tick())
    assert world.stage("ig1")["action"] == "skip", "setup: the real stage does not draw from this campaign"
    assert plan["ig1"]["action"] == "skip" and "no eligible clip" in plan["ig1"]["reason"]


def test_a_clip_of_another_niche_does_not_make_an_account_ready(world):
    """Only a gaming campaign has clips. The podcast accounts must skip with what the stage says; the gaming account posts."""
    g = niche_campaign("play3", 50.0)
    pick_campaign(world.env, g, status="picked")
    world.env.conn.execute("UPDATE campaigns SET score=50 WHERE id=?", (g.id,))
    world.env.conn.commit()
    path = niche_ready_clip(world.env, world.tmp, "g1", g.id, "instagram", 80.0)
    assert path.exists()
    plan = plan_of(world.tick())
    assert world.stage("ig1")["action"] == "skip", "setup: the podcast account cannot post a gaming clip"
    for account in ("ig1", "yt1"):
        assert plan[account]["action"] == "skip", plan[account]
        assert plan[account]["reason"] == world.stage(account)["reason"] != ""
    assert plan["ig_g"]["action"] == "would_post" and plan["ig_g"]["campaign"] == g.title
    assert str(plan["ig_g"]["clip"]) == str(world.stage("ig_g")["clip"])


def test_a_reason_is_the_one_the_post_stage_gives_when_the_daily_cap_is_reached(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    for hours in (2, 4, 6, 8):
        world.published("ig1", NOW - timedelta(hours=hours), "cr-seed")
    res = world.stage("ig1")
    assert res["action"] == "skip", f"setup: four posts today must stop ig1: {res}"
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "skip" and e["reason"] == res["reason"] and e["reason"]
    assert plan_of(world.tick())["yt1"]["action"] in ("would_post", "skip")


def test_a_reason_is_the_one_the_post_stage_gives_during_the_gap_since_the_accounts_last_post(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("ig1", NOW - timedelta(minutes=20), "cr-seed")
    res = world.stage("ig1")
    assert res["action"] == "skip", f"setup: a post 20 minutes ago must hold ig1 back: {res}"
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "skip" and e["reason"] == res["reason"] and e["reason"]


def test_the_machine_wide_gap_shows_on_every_active_accounts_entry(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("yt1", NOW - timedelta(minutes=5), "cr-seed", platform="youtube")
    plan = plan_of(world.tick())
    for account in ("ig1", "ig_g"):
        res = world.stage(account)
        assert res["action"] == "skip", f"setup: {account} is held back by the other account's post: {res}"
        assert plan[account]["action"] == "skip" and plan[account]["reason"] == res["reason"] != ""
    assert plan["ig1"]["reason"] == plan["ig_g"]["reason"], "the same machine-wide reason on every entry"


def test_a_muted_lane_skips_its_accounts_and_the_others_still_plan_to_post(world):
    world.baseline()
    sig = "abcdef123456"
    insert_signature(world.env.conn, sig, lane="post:instagram", status="fixing", muted_at=NOW - timedelta(hours=1))
    plan = plan_of(world.tick())
    assert plan["ig1"]["action"] == "skip" and "self-heal lane muted" in plan["ig1"]["reason"], plan["ig1"]
    assert sig in plan["ig1"]["reason"]
    assert plan["ig1"]["reason"] == world.stage("ig1")["reason"]
    assert plan["yt1"]["action"] == "would_post", "another platform keeps posting while one lane is muted"


def test_the_pause_file_puts_pause_on_every_active_account(world):
    world.baseline()
    assert plan_of(world.tick())["ig1"]["action"] == "would_post", "control: no PAUSE file, it would post"
    world.env.touch_pause()
    plan = plan_of(world.tick(now=NOW + timedelta(minutes=5)))
    for account in ("ig1", "yt1", "ig_g"):
        assert plan[account]["action"] == "skip" and "pause" in plan[account]["reason"].lower(), plan[account]
        assert plan[account]["clip"] == "" and plan[account]["campaign"] == ""


def test_removing_the_pause_file_makes_the_plan_would_post_again(world):
    world.baseline()
    pause = world.env.touch_pause()
    assert plan_of(world.tick())["ig1"]["action"] == "skip"
    pause.unlink()
    assert plan_of(world.tick(now=NOW + timedelta(minutes=5)))["ig1"]["action"] == "would_post"


def test_each_account_entry_agrees_with_the_real_post_stage_in_a_mixed_world(world):
    """Everything at once: a muted lane, a recent post by another account, a gaming clip, a podcast clip."""
    world.baseline()
    g = niche_campaign("play3", 50.0)
    pick_campaign(world.env, g, status="picked")
    niche_ready_clip(world.env, world.tmp, "g1", g.id, "instagram", 80.0)
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("yt1", NOW - timedelta(hours=3), "cr-seed", platform="youtube")
    insert_signature(world.env.conn, "abcdef123456", lane="post:youtube", status="fixing",
                     muted_at=NOW - timedelta(hours=1))
    plan = plan_of(world.tick())
    for account in ("ig1", "yt1", "ig_g"):
        res, e = world.stage(account), plan[account]
        assert e["action"] == res["action"], (account, e, res)
        if res["action"] == "would_post":
            assert str(e["clip"]) == str(res["clip"]) and e["reason"] == ""
        else:
            assert e["reason"] == res["reason"]


# ----------------------------------------------------------------------------------------------------------------
# post_plan: which clip may be the would_post pick
# ----------------------------------------------------------------------------------------------------------------
def _block_world(world, status: str, *, with_posted_at: bool = True):
    """A high scored instagram clip with a row of `status` on the platform (another account, three days ago, no
    fingerprint so only the clip level rule can apply), and a lower scored clean one. Returns (blocked, clean)."""
    world.podcast("cr-base", "Podcast Alpha")
    blocked = world.clip("cr-base", "blocked", 95.0)
    clean = world.clip("cr-base", "clean", 40.0)
    for cid in (blocked, clean):
        payload = json.loads(world.env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
        payload["phash"] = ""
        world.env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
    world.env.conn.commit()
    path = world.env.rows("SELECT path FROM clips WHERE id=?", (blocked,))[0][0]
    world.env.seed.post("ig_g", NOW - timedelta(days=3), platform="instagram", status=status, video_path=path,
                        campaign_id="cr-base", post_url=None, key=f"block-{status}")
    if not with_posted_at:
        world.env.conn.execute("UPDATE posts SET posted_at=NULL WHERE idempotency_key=?", (f"block-{status}",))
        world.env.conn.commit()
    return blocked, clean


def test_control_a_failed_safe_row_does_not_stop_the_high_scored_clip_being_planned(world):
    blocked, _clean = _block_world(world, "failed_safe", with_posted_at=False)
    assert world.stage("ig1")["clip"] == blocked, "setup: a failed_safe row without posted_at leaves the clip eligible"
    assert str(plan_of(world.tick())["ig1"]["clip"]) == str(blocked)


def test_a_failed_safe_row_with_posted_at_stops_the_high_scored_clip_being_planned(world):
    """PS7: a failed_safe row carrying posted_at means the publish click may have happened, so the clip is not planned."""
    blocked, clean = _block_world(world, "failed_safe", with_posted_at=True)
    assert world.stage("ig1")["clip"] == clean, "setup: a failed_safe row carrying posted_at blocks the clip"
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post"
    assert str(e["clip"]) == str(clean) != str(blocked), "a failed_safe row with posted_at must not be planned"


@pytest.mark.parametrize("status", BLOCKING_STATUSES)
def test_a_clip_with_a_blocking_post_on_the_platform_is_not_the_planned_pick(world, status):
    blocked, clean = _block_world(world, status)
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post"
    assert str(e["clip"]) == str(clean) != str(blocked), f"a {status} row uses the clip up on instagram"


@pytest.mark.parametrize("status", BLOCKING_STATUSES)
def test_when_the_only_clip_has_a_blocking_post_the_account_skips_with_the_stage_reason(world, status):
    world.podcast("cr-base", "Podcast Alpha")
    only = world.clip("cr-base", "only", 95.0, phash="")
    path = world.env.rows("SELECT path FROM clips WHERE id=?", (only,))[0][0]
    world.env.seed.post("ig_g", NOW - timedelta(days=3), platform="instagram", status=status, video_path=path,
                        campaign_id="cr-base", post_url=None, key=f"block-{status}")
    res = world.stage("ig1")
    assert res["action"] == "skip", f"setup: the real stage refuses the clip: {res}"
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "skip" and e["clip"] == "" and e["reason"] == res["reason"]


@pytest.mark.parametrize("status", NOT_READY_CLIP_STATUSES)
def test_a_clip_that_is_not_ready_is_never_the_planned_pick(world, status):
    world.podcast("cr-base", "Podcast Alpha")
    top = world.clip("cr-base", "top", 99.0)
    low = world.clip("cr-base", "low", 30.0)
    set_clip_status(world, top, status)
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(low), \
        f"the {status} clip scores higher but is not ready: {e}"


@pytest.mark.parametrize("status", NOT_READY_CLIP_STATUSES)
def test_with_only_a_non_ready_clip_nobody_would_post(world, status):
    world.podcast("cr-base", "Podcast Alpha")
    for clip_id in world.clips_for_both("cr-base", "a", 99.0).values():
        set_clip_status(world, clip_id, status)
    for account, e in plan_of(world.tick()).items():
        assert e["action"] == "skip" and e["clip"] == "", (account, e)
        if e["active"]:
            assert "no eligible clip" in e["reason"], (account, e)


def test_a_would_post_clip_always_belongs_to_a_campaign_that_accepts_the_accounts_platform(world):
    both = ["instagram", "youtube"]
    for cid, title, platforms, score in (("cr-ig", "Instagram Only Show", ["instagram"], 99.0),
                                         ("cr-yt", "Youtube Only Show", ["youtube"], 98.0),
                                         ("cr-both", "Both Platforms Show", both, 20.0)):
        world.podcast(cid, title, platforms=platforms, cpm_by_platform={p: 3.0 for p in platforms}, score=score)
        world.clips_for_both(cid, "a", 80.0)
    accepts = {"Instagram Only Show": {"instagram"}, "Youtube Only Show": {"youtube"},
               "Both Platforms Show": {"instagram", "youtube"}}
    plan = plan_of(world.tick())
    for account in ("ig1", "yt1", "ig_g"):
        e = plan[account]
        if e["action"] == "would_post":
            assert e["platform"] in accepts[e["campaign"]], f"{account} would post a clip of {e['campaign']}: {e}"
    assert plan["ig1"]["action"] == "would_post" and plan["ig1"]["campaign"] in ("Instagram Only Show", "Both Platforms Show")
    assert plan["yt1"]["action"] == "would_post" and plan["yt1"]["campaign"] in ("Youtube Only Show", "Both Platforms Show")
    for account in ("ig1", "yt1"):
        res = world.stage(account)
        assert str(plan[account]["clip"]) == str(res["clip"])


def test_a_campaign_that_accepts_no_platform_of_the_account_is_never_named(world):
    world.podcast("cr-yt", "Youtube Only Show", platforms=["youtube"], cpm_by_platform={"youtube": 3.0})
    world.clips_for_both("cr-yt", "a", 90.0)
    e = plan_of(world.tick())["ig1"]
    assert world.stage("ig1")["action"] == "skip", "setup: the real stage cannot post a youtube only campaign to instagram"
    assert e["action"] == "skip" and e["campaign"] == "" and e["clip"] == ""


# ================================================================================================================
# read only
# ================================================================================================================
def test_the_tick_changes_no_clip_post_submission_or_campaign_row(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    p = world.published("ig1", NOW - timedelta(hours=5), "cr-seed")
    world.env.seed.submission(p, "cr-seed", status="submitted", ref="mk-1")
    before = world.snapshot()
    world.tick()
    assert world.snapshot() == before


def test_the_clips_table_is_identical_before_and_after_every_tick(world):
    world.baseline()
    before = world.table("clips")
    for minutes in (0, 5, 10):
        world.tick(now=NOW + timedelta(minutes=minutes))
        assert world.table("clips") == before


def test_ticking_twice_gives_the_same_plan(world):
    world.baseline()
    world.podcast("cr-two", "Podcast Beta")
    world.clips_for_both("cr-two", "b", 70.0)
    first = world.tick()["post_plan"]
    second = world.tick()["post_plan"]
    assert first == second and first


def test_ticking_twice_gives_the_same_plan_when_everything_is_skipped(world):
    world.baseline()
    world.env.touch_pause()
    assert world.tick()["post_plan"] == world.tick()["post_plan"]


def _near_duplicate_world(world):
    """A clip already went out; a ready clip with the same fingerprint is what the real post stage marks excluded."""
    world.podcast("cr-base", "Podcast Alpha")
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    posted = world.clip("cr-base", "went-out", 90.0, phash="dup-print")
    world.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (posted,))
    world.env.seed.post("ig1", NOW - timedelta(hours=10), campaign_id="cr-base", status="published")
    world.env.conn.execute("UPDATE posts SET clip_id=? WHERE id=(SELECT MAX(id) FROM posts)", (posted,))
    world.env.conn.commit()
    return world.clip("cr-base", "twin", 60.0, phash="dup-print")


def test_a_clip_the_real_post_stage_would_exclude_is_not_marked_by_the_tick(world, monkeypatch):
    twin = _near_duplicate_world(world)
    assert world.env.rows("SELECT status FROM clips WHERE id=?", (twin,)) == [("ready",)]
    for minutes in (0, 5):
        world.tick(now=NOW + timedelta(minutes=minutes))
    assert world.env.rows("SELECT status FROM clips WHERE id=?", (twin,)) == [("ready",)], \
        "the status tick must not mark clips excluded"


def test_control_the_real_post_stage_does_mark_that_clip_excluded(world, monkeypatch):
    """Proves the setup above is a real trigger: the same world, a real (stubbed browser) post run, the twin is excluded."""
    from test_selfheal_loop import install_post, install_submit, post_result

    twin = _near_duplicate_world(world)
    install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    from autoclip import loop

    # Instagram posts one clip a day until the account has four posting days, so the stage is only due to post on a
    # local day after the seeded post's day (NOW is 12:00 UTC, the post is at 02:00 UTC the same day, the window is 0 to 23).
    next_day = timedelta(days=1)
    for hours in (0, 4, 8):
        loop.post_stage(world.env.conn, world.env.cfg, now=NOW + next_day + timedelta(hours=hours), account_id="ig1")
    assert world.env.rows("SELECT status FROM clips WHERE id=?", (twin,)) == [("excluded",)], \
        "setup: the real stage must exclude the near duplicate, otherwise the test above proves nothing"


def test_the_tick_does_not_start_the_posting_retry_wait_or_other_post_stage_state(world):
    world.baseline()
    before = world.snapshot()["kv"]
    world.tick()
    world.tick(now=NOW + timedelta(minutes=1))
    assert world.snapshot()["kv"] == before


def test_building_the_plan_never_opens_a_browser_or_touches_the_network(world, browser, guards):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    p = world.published("ig1", NOW - timedelta(hours=5), "cr-seed")
    world.env.seed.submission(p, "cr-seed")
    browser.reset()
    world.tick()
    assert not browser.touched and browser.calls == []
    assert guards.net == [] and guards.proc == []


def test_nothing_in_the_world_is_a_flag_set_by_the_tick(world):
    from autoclip import db

    world.baseline()
    world.podcast("cr-x", "Podcast Gamma")
    world.tick()
    assert db.kv_get(world.env.conn, "requires_sound:cr-x") in (None, "")


# ================================================================================================================
# campaigns
# ================================================================================================================
LIVE_PROBE = ["new", "open", "picked", "joined", "applied", "expired", "skipped", "rejected", "archived"]


@pytest.mark.parametrize("status", LIVE_PROBE)
def test_an_unworked_campaign_is_listed_exactly_when_the_post_stage_draws_clips_from_it(world, status):
    """Amendment 1, part 2: a campaign with no clip and no post is listed only when it is live. Liveness is read
    from the real post stage (give the campaign a clip, ask, then take the clip away again)."""
    c = world.podcast("cr-probe", "Podcast Probe", status=status)
    world.clips_for_both(c.id, "a")
    live = world.stage("ig1")["action"] == "would_post"
    world.env.conn.execute("DELETE FROM clips WHERE campaign_id=?", (c.id,))
    world.env.conn.commit()
    listed = [e["id"] for e in world.tick()["campaigns"]]
    assert (c.id in listed) is live, f"status {status!r}: the stage draws from it: {live}, listed: {listed}"


@pytest.mark.parametrize("status", LIVE_PROBE)
def test_a_campaign_of_any_status_with_a_clip_is_listed(world, status):
    c = world.podcast("cr-probe", "Podcast Probe", status=status)
    world.clip(c.id, "a")
    assert [(e["id"], e["status"]) for e in world.tick()["campaigns"]] == [("cr-probe", status)]


@pytest.mark.parametrize("status", ["rejected", "expired", "applied", "skipped", "archived", "new"])
def test_non_live_campaigns_with_a_clip_or_a_post_are_listed_and_one_with_neither_is_not(world, status):
    world.podcast("cr-clip", "Show With Clip", status=status)
    world.podcast("cr-post", "Show With Post", status=status)
    world.podcast("cr-none", "Show With Nothing", status=status)
    world.clip("cr-clip", "a")
    world.published("ig1", NOW - timedelta(days=2), "cr-post")
    got = [(e["id"], e["ready"], e["posts"]) for e in world.tick()["campaigns"]]
    assert got == [("cr-post", 0, 1), ("cr-clip", 1, 0)], "the one with a post has more posts, so it comes first"


@pytest.mark.parametrize("clip_status", NOT_READY_CLIP_STATUSES)
def test_a_non_live_campaign_whose_only_clip_has_any_other_status_is_still_listed(world, clip_status):
    world.podcast("cr-x", "Rejected Show", status="rejected")
    set_clip_status(world, world.clip("cr-x", "a"), clip_status)
    got = world.tick()["campaigns"]
    assert [(e["id"], e["status"], e["ready"], e["posts"]) for e in got] == [("cr-x", "rejected", 0, 0)]


@pytest.mark.parametrize("post_status", NOT_PUBLISHED_POST_STATUSES + ["published"])
def test_a_non_live_campaign_whose_only_post_has_any_status_is_listed_as_worked(world, post_status):
    world.podcast("cr-x", "Expired Show", status="expired")
    world.published("ig1", NOW - timedelta(days=2), "cr-x", status=post_status, post_url=None)
    got = world.tick()["campaigns"]
    assert [(e["id"], e["posts"], e["posted"]) for e in got] == [("cr-x", 1, 1 if post_status == "published" else 0)]


def test_setup_at_least_one_status_is_live_and_one_is_not(world):
    assert world.podcast("cr-probe", "Podcast Probe", status="picked")
    world.clips_for_both("cr-probe", "a")
    assert [e["id"] for e in world.tick()["campaigns"]] == ["cr-probe"]
    world.podcast("cr-dead", "Podcast Dead", status="new")
    assert [e["id"] for e in world.tick()["campaigns"]] == ["cr-probe"]


def test_every_campaign_entry_has_exactly_the_documented_fields_and_types(world):
    world.baseline()
    (e,) = world.tick()["campaigns"]
    assert set(e) == CAMPAIGN_KEYS, e
    assert e["id"] == "cr-base" and e["title"] == "Podcast Alpha"
    assert e["status"] == "picked"
    assert sorted(e["platforms"]) == ["instagram", "youtube"] and all(isinstance(p, str) for p in e["platforms"])
    assert isinstance(e["requires_sound"], bool) and isinstance(e["ready"], int) and isinstance(e["posted"], int)
    assert isinstance(e["min_views"], int) and isinstance(e["cpm"], dict) and isinstance(e["rule_links"], list)
    assert e["max_payout"] is None or isinstance(e["max_payout"], float)
    assert e["min_engagement_pct"] is None or (
        isinstance(e["min_engagement_pct"], (int, float)) and not isinstance(e["min_engagement_pct"], bool)
    )
    assert isinstance(e["posts"], int) and not isinstance(e["posts"], bool) and e["posts"] == 0
    assert isinstance(e["niche"], str) and isinstance(e["requirements"], str)
    assert re.fullmatch(r"c_[0-9a-f]{16}", e["key"]) and e["closed"] is False
    assert e["paused"] is None or isinstance(e["paused"], bool)
    for k in ("paused_why", "gated_why", "market_id", "url", "ends_at"):
        assert e[k] is None or isinstance(e[k], str), (k, e[k])
    assert e["budget_read_at"] is None or isinstance(e["budget_read_at"], str)
    for k in ("budget_total", "budget_spent"):
        assert e[k] is None or isinstance(e[k], float), (k, e[k])
    assert isinstance(e["need"], dict) and all(v is None or isinstance(v, int) for v in e["need"].values())


def test_campaigns_are_ordered_by_title(world):
    for cid, title in (("cr-3", "Charlie Podcast"), ("cr-1", "Alpha Podcast"), ("cr-4", "Delta Podcast"),
                       ("cr-2", "Bravo Podcast")):
        world.podcast(cid, title)
    titles = [e["title"] for e in world.tick()["campaigns"]]
    assert titles == ["Alpha Podcast", "Bravo Podcast", "Charlie Podcast", "Delta Podcast"]


def test_ready_counts_clips_with_status_ready_and_posted_counts_published_posts(world):
    world.podcast("cr-n", "Podcast Counts")
    world.podcast("cr-other", "Podcast Other")
    for i in range(3):
        world.clip("cr-n", f"r{i}", 60.0 + i)
    gone = world.clip("cr-n", "gone", 10.0)
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (gone,))
    world.clip("cr-other", "r", 50.0)
    world.env.conn.commit()
    world.published("ig1", NOW - timedelta(hours=9), "cr-n")
    world.published("yt1", NOW - timedelta(hours=8), "cr-n", platform="youtube")
    world.env.seed.post("ig1", NOW - timedelta(hours=7), campaign_id="cr-n", status="failed_safe", post_url=None)
    world.env.seed.post("ig1", NOW - timedelta(hours=6), campaign_id="cr-other", status="published")
    world.env.conn.execute("UPDATE clips SET status='posted' WHERE id IN (SELECT clip_id FROM posts)")
    world.env.conn.commit()
    by_id = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by_id["cr-n"]["ready"], by_id["cr-n"]["posted"]) == (3, 2)
    assert (by_id["cr-other"]["ready"], by_id["cr-other"]["posted"]) == (1, 1)


def test_a_campaign_with_nothing_yet_counts_zero(world):
    world.podcast("cr-empty", "Podcast Empty")
    (e,) = world.tick()["campaigns"]
    assert (e["ready"], e["posted"], e["posts"]) == (0, 0, 0)


def test_requires_sound_is_true_exactly_for_the_campaign_with_a_live_flag(world):
    from autoclip import db

    world.podcast("cr-flag", "Podcast Flagged")
    world.podcast("cr-plain", "Podcast Plain")
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(NOW - timedelta(hours=2)))
    got = {e["id"]: e["requires_sound"] for e in world.tick()["campaigns"]}
    assert got == {"cr-flag": True, "cr-plain": False}


def test_a_flag_older_than_seven_days_does_not_count(world):
    from autoclip import db

    world.podcast("cr-old", "Podcast Old Flag")
    db.kv_set(world.env.conn, "requires_sound:cr-old", iso(NOW - timedelta(days=8)))
    assert [e["requires_sound"] for e in world.tick()["campaigns"]] == [False]


def test_the_flag_follows_the_database_when_it_is_cleared_and_set_again(world):
    from autoclip import db

    world.podcast("cr-t", "Podcast Toggle")
    assert world.tick()["campaigns"][0]["requires_sound"] is False
    db.kv_set(world.env.conn, "requires_sound:cr-t", iso(NOW - timedelta(minutes=30)))
    assert world.tick(now=NOW + timedelta(minutes=1))["campaigns"][0]["requires_sound"] is True
    db.kv_set(world.env.conn, "requires_sound:cr-t", iso(NOW - timedelta(days=9)))
    assert world.tick(now=NOW + timedelta(minutes=2))["campaigns"][0]["requires_sound"] is False


def test_requirements_carry_the_campaigns_brief_text(world):
    world.podcast("cr-b", "Podcast Brief", brief="Clip the guest stories. Add captions and tag the show.")
    (e,) = world.tick()["campaigns"]
    assert "Clip the guest stories" in e["requirements"] and "tag the show" in e["requirements"]


def test_requirements_are_cut_to_at_most_600_characters(world):
    long_brief = " ".join(f"Rule{i} clip the best part." for i in range(120))
    assert len(long_brief) > 2000
    world.podcast("cr-l", "Podcast Long", brief=long_brief)
    (e,) = world.tick()["campaigns"]
    assert 400 <= len(e["requirements"]) <= 600, len(e["requirements"])
    assert e["requirements"].startswith("Rule0 clip the best part.")
    assert "Rule119" not in e["requirements"]


def test_a_brief_of_exactly_600_characters_is_not_cut(world):
    brief = ("a" * 9 + " ") * 59 + "a" * 9
    assert len(brief) == 599
    world.podcast("cr-x", "Podcast Edge", brief=brief)
    assert world.tick()["campaigns"][0]["requirements"] == brief


def test_requirements_pass_through_redaction_and_never_leak_secrets(world):
    brief = (f"Use the shared login. Cookie: sessionid={LEAK_SESSION}; csrftoken={LEAK_CSRF} "
             f"Authorization: Bearer {LEAK_BEARER} then clip the best moments.")
    world.podcast("cr-s", "Podcast Secret", brief=brief)
    st = world.tick()
    blobs = (dump(st), world.desk.status_file.read_text(encoding="utf-8"), repr(world.desk.publish.calls))
    for secret in (LEAK_SESSION, LEAK_CSRF, LEAK_BEARER):
        for blob in blobs:
            assert secret not in blob, f"{secret} leaked"
    assert "Use the shared login" in st["campaigns"][0]["requirements"], "the rest of the brief is still reported"


def test_with_more_than_forty_unworked_live_campaigns_the_cut_falls_on_the_end_of_the_title_order(world):
    for i in range(45):
        world.podcast(f"cr-{i:02d}", f"Podcast {i:02d}")
    entries = world.tick()["campaigns"]
    assert [e["title"] for e in entries] == [f"Podcast {i:02d}" for i in range(40)]
    assert len({e["id"] for e in entries}) == 40


def test_worked_campaigns_all_survive_the_cap_and_the_cut_falls_on_the_tail_of_the_live_ones(world):
    """Five worked non-live campaigns whose titles sort AFTER every live title, and 45 unworked live ones."""
    for i in range(5):
        cid = f"cr-w{i}"
        world.podcast(cid, f"Zz Worked {i}", status="rejected")
        world.clip(cid, "a")
    for i in range(45):
        world.podcast(f"cr-l{i:02d}", f"Live {i:02d}")
    entries = world.tick()["campaigns"]
    assert [e["title"] for e in entries] == [f"Zz Worked {i}" for i in range(5)] + [f"Live {i:02d}" for i in range(35)]
    assert len(entries) == 40


def test_forty_five_worked_campaigns_fill_the_list_and_no_unworked_live_one_gets_in(world):
    for i in range(45):
        cid = f"cr-w{i:02d}"
        world.podcast(cid, f"Worked {i:02d}", status="expired")
        world.clip(cid, "a")
    for i in range(10):
        world.podcast(f"cr-l{i}", f"Aaa Live {i}")
    entries = world.tick()["campaigns"]
    assert [e["title"] for e in entries] == [f"Worked {i:02d}" for i in range(40)], \
        "equal posts and ready: title order; the cap removes from the end; live Aaa titles do not jump the queue"


def test_a_live_campaign_that_is_worked_is_listed_once_in_the_worked_group(world):
    world.podcast("cr-live-worked", "Zulu Live Worked", status="picked")
    world.clip("cr-live-worked", "a")
    world.podcast("cr-live-idle", "Alpha Live Idle", status="picked")
    ids = [e["id"] for e in world.tick()["campaigns"]]
    assert ids == ["cr-live-worked", "cr-live-idle"]


def test_forty_live_campaigns_are_all_listed(world):
    for i in range(40):
        world.podcast(f"cr-{i:02d}", f"Podcast {i:02d}")
    assert len(world.tick()["campaigns"]) == 40


def test_no_live_campaign_means_an_empty_list_and_no_error(world):
    st = world.tick()
    assert st["campaigns"] == [] and errors_of(st) == []


# ----------------------------------------------------------------------------------------------------------------
# status discrimination: every neighbouring value of each filter word in the spec
# ----------------------------------------------------------------------------------------------------------------


def set_clip_status(world, clip_id: int, status: str) -> None:
    world.env.conn.execute("UPDATE clips SET status=? WHERE id=?", (status, clip_id))
    world.env.conn.commit()


def test_ready_counts_only_clips_whose_status_is_exactly_ready(world):
    world.podcast("cr-a", "Podcast Aaa")
    world.podcast("cr-b", "Podcast Bbb")
    world.clip("cr-a", "ready-1", 70.0)
    world.clip("cr-a", "ready-2", 71.0)
    for i, status in enumerate(NOT_READY_CLIP_STATUSES):
        set_clip_status(world, world.clip("cr-a", f"other-{i}", 60.0 + i), status)
    for i in range(4):
        world.clip("cr-b", f"b-ready-{i}", 50.0 + i)
    set_clip_status(world, world.clip("cr-b", "b-posted", 40.0), "posted")
    by_id = {e["id"]: e for e in world.tick()["campaigns"]}
    assert by_id["cr-a"]["ready"] == 2, "five clips of other statuses sit on the same campaign"
    assert by_id["cr-b"]["ready"] == 4, "clips of another campaign are not mixed in"


@pytest.mark.parametrize("status", NOT_READY_CLIP_STATUSES)
def test_a_clip_of_any_other_status_alone_counts_zero_ready(world, status):
    world.podcast("cr-a", "Podcast Aaa")
    set_clip_status(world, world.clip("cr-a", "x", 70.0), status)
    assert [e["ready"] for e in world.tick()["campaigns"]] == [0]


def test_posted_counts_only_posts_whose_status_is_exactly_published(world):
    world.podcast("cr-a", "Podcast Aaa")
    world.podcast("cr-b", "Podcast Bbb")
    for i, status in enumerate(NOT_PUBLISHED_POST_STATUSES):
        world.env.seed.post("ig1", NOW - timedelta(days=3, hours=i), campaign_id="cr-a", status=status, post_url=None)
    world.env.seed.post("ig1", NOW - timedelta(days=2), campaign_id="cr-a", status="published")
    world.env.seed.post("yt1", NOW - timedelta(days=2, hours=1), platform="youtube", campaign_id="cr-a",
                        status="published", post_url="https://www.youtube.com/shorts/two")
    for i in range(3):
        world.env.seed.post("ig1", NOW - timedelta(days=1, hours=i), campaign_id="cr-b", status="published")
    world.env.seed.post("ig1", NOW - timedelta(days=4), campaign_id="cr-b", status="failed_safe", post_url=None)
    by_id = {e["id"]: e for e in world.tick()["campaigns"]}
    assert by_id["cr-a"]["posted"] == 2, "two published posts (two accounts, two platforms) among eight other statuses"
    assert by_id["cr-b"]["posted"] == 3, "published posts of the other campaign are not mixed in"


@pytest.mark.parametrize("status", NOT_PUBLISHED_POST_STATUSES)
def test_a_post_of_any_other_status_alone_counts_zero_posted(world, status):
    world.podcast("cr-a", "Podcast Aaa")
    world.env.seed.post("ig1", NOW - timedelta(days=2), campaign_id="cr-a", status=status, post_url=None)
    assert [e["posted"] for e in world.tick()["campaigns"]] == [0]


def test_one_published_post_counts_one(world):
    world.podcast("cr-a", "Podcast Aaa")
    world.env.seed.post("ig1", NOW - timedelta(days=2), campaign_id="cr-a", status="published")
    assert [e["posted"] for e in world.tick()["campaigns"]] == [1]


# ----------------------------------------------------------------------------------------------------------------
# Amendment 1: worked first, ordered by posts, then ready, then title
# ----------------------------------------------------------------------------------------------------------------
def make_posts(world, cid: str, n: int, status: str = "published", start_hours: int = 100, platform: str = "instagram"):
    account = "ig1" if platform == "instagram" else "yt1"
    for i in range(n):
        world.published(account, NOW - timedelta(hours=start_hours + i * 5), cid, platform=platform, status=status,
                        post_url=None if status != "published" else None)


def ids_of(world) -> list[str]:
    return [e["id"] for e in world.tick()["campaigns"]]


def test_worked_campaigns_come_before_unworked_live_ones_whatever_their_titles(world):
    world.podcast("cr-idle", "Aaa Idle Live", status="picked")
    world.podcast("cr-gone", "Zzz Rejected Worked", status="rejected")
    world.clip("cr-gone", "a")
    assert ids_of(world) == ["cr-gone", "cr-idle"]


def test_worked_campaigns_are_ordered_by_number_of_posts_first_not_by_ready_clips(world):
    world.podcast("cr-few", "Aaa Few Posts", status="joined")
    world.podcast("cr-many", "Zzz Many Posts", status="rejected")
    for i in range(5):
        world.clip("cr-few", f"r{i}")           # five ready clips
    make_posts(world, "cr-few", 1)              # one post
    make_posts(world, "cr-many", 3)             # three posts, no ready clip
    by = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by["cr-few"]["ready"], by["cr-few"]["posts"], by["cr-many"]["ready"], by["cr-many"]["posts"]) == (5, 1, 0, 3)
    assert ids_of(world) == ["cr-many", "cr-few"]


def test_posts_of_every_status_count_for_the_order_not_only_published_ones(world):
    world.podcast("cr-pub", "Aaa One Published", status="joined")
    world.podcast("cr-fail", "Zzz Two Failed Safe", status="joined")
    make_posts(world, "cr-pub", 1, status="published")
    make_posts(world, "cr-fail", 2, status="failed_safe")
    by = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by["cr-pub"]["posts"], by["cr-pub"]["posted"]) == (1, 1)
    assert (by["cr-fail"]["posts"], by["cr-fail"]["posted"]) == (2, 0)
    assert ids_of(world) == ["cr-fail", "cr-pub"], "two failed_safe posts outrank one published post"


def test_with_equal_posts_the_one_with_more_ready_clips_comes_first(world):
    world.podcast("cr-less", "Aaa Less Ready", status="joined")
    world.podcast("cr-more", "Zzz More Ready", status="joined")
    make_posts(world, "cr-less", 2)
    make_posts(world, "cr-more", 2)
    world.clip("cr-less", "r0")
    for i in range(4):
        world.clip("cr-more", f"r{i}")
    by = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by["cr-less"]["posts"], by["cr-less"]["ready"], by["cr-more"]["posts"], by["cr-more"]["ready"]) == (2, 1, 2, 4)
    assert ids_of(world) == ["cr-more", "cr-less"]


def test_only_clips_with_status_ready_count_in_the_ready_tie_break(world):
    world.podcast("cr-a", "Aaa Many Clips But Used", status="joined")
    world.podcast("cr-b", "Zzz One Ready Clip", status="joined")
    make_posts(world, "cr-a", 1)
    make_posts(world, "cr-b", 1)
    for i in range(4):
        set_clip_status(world, world.clip("cr-a", f"x{i}"), ["posted", "excluded", "failed", "blocked"][i])
    world.clip("cr-b", "r0")
    by = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by["cr-a"]["ready"], by["cr-b"]["ready"]) == (0, 1)
    assert ids_of(world) == ["cr-b", "cr-a"]


def test_with_equal_posts_and_ready_the_title_decides(world):
    for cid, title in (("cr-3", "Charlie Show"), ("cr-1", "Alpha Show"), ("cr-2", "Bravo Show")):
        world.podcast(cid, title, status="joined")
        make_posts(world, cid, 1)
        world.clip(cid, "r0")
    assert [e["title"] for e in world.tick()["campaigns"]] == ["Alpha Show", "Bravo Show", "Charlie Show"]


def test_all_three_tie_levels_in_one_list(world):
    """posts 3 | posts 2 ready 2 | posts 2 ready 1 titles Bravo then Charlie | live idle."""
    spec = [("cr-p3", "Zzz Three Posts", 3, 0), ("cr-p2r2", "Yyy Two Posts Two Ready", 2, 2),
            ("cr-c", "Charlie Two Posts One Ready", 2, 1), ("cr-b", "Bravo Two Posts One Ready", 2, 1)]
    for cid, title, posts, ready in spec:
        world.podcast(cid, title, status="rejected")
        make_posts(world, cid, posts)
        for i in range(ready):
            world.clip(cid, f"r{i}")
    world.podcast("cr-idle", "Aaa Idle", status="picked")
    assert ids_of(world) == ["cr-p3", "cr-p2r2", "cr-b", "cr-c", "cr-idle"]


def test_a_campaign_whose_only_post_is_failed_safe_counts_as_worked(world):
    world.podcast("cr-idle", "Aaa Idle Live", status="picked")
    world.podcast("cr-fs", "Zzz Failed Safe Only", status="joined")
    make_posts(world, "cr-fs", 1, status="failed_safe")
    got = world.tick()["campaigns"]
    assert [(e["id"], e["posts"], e["posted"], e["ready"]) for e in got] == [("cr-fs", 1, 0, 0), ("cr-idle", 0, 0, 0)]


def test_posts_counts_posts_of_every_status_and_posted_only_published_ones(world):
    world.podcast("cr-a", "Podcast Aaa")
    world.podcast("cr-b", "Podcast Bbb")
    for i, status in enumerate(NOT_PUBLISHED_POST_STATUSES):
        world.published("ig1", NOW - timedelta(days=3, hours=i), "cr-a", status=status, post_url=None)
    world.published("ig1", NOW - timedelta(days=2), "cr-a")
    world.published("yt1", NOW - timedelta(days=2, hours=1), "cr-a", platform="youtube", post_url="https://www.youtube.com/shorts/x")
    for i in range(3):
        world.published("ig1", NOW - timedelta(days=1, hours=i), "cr-b")
    by_id = {e["id"]: e for e in world.tick()["campaigns"]}
    assert (by_id["cr-a"]["posts"], by_id["cr-a"]["posted"]) == (10, 2)
    assert (by_id["cr-b"]["posts"], by_id["cr-b"]["posted"]) == (3, 3)


# ================================================================================================================
# recent_posts
# ================================================================================================================
def seed_history(world, n: int, campaign_id: str = "cr-base") -> list[int]:
    """n published posts, oldest first, one every 10 minutes ending 10 minutes before NOW. Returns the post ids."""
    ids = []
    for i in range(n):
        account = "ig1" if i % 2 == 0 else "yt1"
        platform = "instagram" if account == "ig1" else "youtube"
        ids.append(world.env.seed.post(account, NOW - timedelta(minutes=10 * (n - i)) - timedelta(hours=12),
                                       platform=platform, campaign_id=campaign_id))
    return ids


def test_recent_posts_are_newest_first(world):
    world.podcast("cr-base", "Podcast Alpha")
    ids = seed_history(world, 6)
    assert [e["id"] for e in world.tick()["recent_posts"]] == list(reversed(ids))


def test_recent_posts_are_limited_to_the_15_most_recent(world):
    world.podcast("cr-base", "Podcast Alpha")
    ids = seed_history(world, 22)
    got = [e["id"] for e in world.tick()["recent_posts"]]
    assert len(got) == 15
    assert got == list(reversed(ids))[:15]
    assert ids[0] not in got and ids[-1] in got


def test_fewer_than_15_posts_are_all_listed_and_none_means_an_empty_list(world):
    assert world.tick()["recent_posts"] == []
    world.podcast("cr-base", "Podcast Alpha")
    seed_history(world, 3)
    assert len(world.tick()["recent_posts"]) == 3


def test_recent_posts_order_follows_time_when_a_row_was_inserted_late(world):
    world.podcast("cr-base", "Podcast Alpha")
    newest = world.env.seed.post("ig1", NOW - timedelta(hours=1), campaign_id="cr-base")
    oldest = world.env.seed.post("yt1", NOW - timedelta(hours=30), platform="youtube", campaign_id="cr-base")
    middle = world.env.seed.post("ig1", NOW - timedelta(hours=10), campaign_id="cr-base")
    assert [e["id"] for e in world.tick()["recent_posts"]] == [newest, middle, oldest]


def test_each_recent_post_row_carries_its_own_status_and_submission_exactly_as_stored(world):
    """A mix of post statuses and submission statuses (and no submission) in one fixture: no cross-row mixups."""
    world.podcast("cr-a", "Podcast Aaa")
    world.podcast("cr-b", "Podcast Bbb")
    # (account, platform, campaign, post status, url, submission status or None, ref)
    spec = [
        ("ig1", "instagram", "cr-a", "published", "https://www.instagram.com/reel/P0/", "submitted", "mk-0"),
        ("yt1", "youtube", "cr-b", "failed_safe", None, None, ""),
        ("ig1", "instagram", "cr-b", "unknown", None, "expired", "mk-2"),
        ("ig_g", "instagram", "cr-a", "published", "https://www.instagram.com/reel/P3/", None, ""),
        ("yt1", "youtube", "cr-a", "pending", None, "submitted", "mk-4"),
        ("ig1", "instagram", "cr-a", "lost", None, "rejected", "mk-5"),
        ("yt1", "youtube", "cr-b", "published", "https://www.youtube.com/shorts/P6", "approved", ""),
        ("ig_g", "instagram", "cr-b", "failed", None, "expired", "mk-7"),
        ("ig1", "instagram", "cr-a", "published", "https://www.instagram.com/reel/P8/", "paid", "mk-8"),
    ]
    titles = {"cr-a": "Podcast Aaa", "cr-b": "Podcast Bbb"}
    expected = {}
    for i, (account, platform, cid, status, url, sub, ref) in enumerate(spec):
        pid = world.env.seed.post(account, NOW - timedelta(hours=40 - i), platform=platform, campaign_id=cid,
                                  status=status, post_url=url)
        if sub is not None:
            world.env.seed.submission(pid, cid, status=sub, ref=ref)
        expected[pid] = dict(id=pid, account=account, platform=platform, campaign=titles[cid], status=status,
                             url=url or "", submission=sub or "none", submission_ref=ref)
    got = world.tick()["recent_posts"]
    assert len(got) == len(spec) == 9
    for e in got:
        want = expected[e["id"]]
        assert {k: e[k] for k in want} == want, f"row {e['id']} mixed up: {e} vs {want}"
    assert sorted(e["id"] for e in got) == sorted(expected)


def test_every_recent_post_entry_has_exactly_the_documented_fields_and_types(world):
    world.podcast("cr-base", "Podcast Alpha")
    seed_history(world, 2)
    for e in world.tick()["recent_posts"]:
        assert set(e) == POST_KEYS, e
        assert isinstance(e["id"], int) and not isinstance(e["id"], bool)
        for k in POST_TEXT_KEYS:
            assert isinstance(e[k], str), (k, e[k])
        assert e["views"] is None or (isinstance(e["views"], int) and not isinstance(e["views"], bool)), e["views"]
        assert isinstance(e["views_at"], str) and isinstance(e["est_usd"], float) and isinstance(e["paid_usd"], float)
        assert isinstance(e["min_views"], int) and not isinstance(e["min_views"], bool)
        assert e["warmup"] is False and e["unpaid"] is False and re.fullmatch(r"c_[0-9a-f]{16}", e["campaign_key"])
        for k in ("net_usd", "est_payable_usd"):
            assert e[k] is None or isinstance(e[k], float), (k, e[k])
        for k in ("market_status", "rejection_note"):
            assert e[k] is None or isinstance(e[k], str), (k, e[k])
        assert e["need"] is None or isinstance(e["need"], int)
        pr = e["pay_reason"]
        assert isinstance(pr, dict) and set(pr) == PAY_REASON_KEYS, pr
        assert isinstance(pr["code"], str) and pr["code"] in PAY_REASON_CODES, pr
        assert isinstance(pr["text"], str) and pr["text"].strip(), pr
        for k in ("have", "need"):
            assert pr[k] is None or (isinstance(pr[k], (int, float)) and not isinstance(pr[k], bool)), (k, pr)
        assert isinstance(pr["also"], list), pr
        assert all(isinstance(c, str) and c in PAY_REASON_CODES for c in pr["also"]), pr
        assert pr["code"] not in pr["also"], pr


def test_a_recent_post_carries_its_account_platform_status_url_time_and_campaign_title(world):
    world.podcast("cr-base", "Podcast Alpha")
    when = NOW - timedelta(hours=3)
    pid = world.env.seed.post("yt1", when, platform="youtube", campaign_id="cr-base",
                              post_url="https://www.youtube.com/shorts/abc123")
    (e,) = world.tick()["recent_posts"]
    assert e["id"] == pid and e["account"] == "yt1" and e["platform"] == "youtube"
    assert e["status"] == "published" and e["url"] == "https://www.youtube.com/shorts/abc123"
    assert e["campaign"] == "Podcast Alpha"
    assert "2026-12-01" in e["posted_at"] and "09:00" in e["posted_at"]


def test_a_post_without_a_url_or_error_has_empty_strings(world):
    world.podcast("cr-base", "Podcast Alpha")
    world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base", status="failed_safe", post_url=None)
    (e,) = world.tick()["recent_posts"]
    assert e["status"] == "failed_safe" and e["url"] == "" and e["error"] == ""


def test_a_failed_posts_error_text_is_reported(world):
    world.podcast("cr-base", "Podcast Alpha")
    world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base", status="failed_safe", post_url=None,
                        error="selector timeout waiting for the Share button")
    (e,) = world.tick()["recent_posts"]
    assert e["error"] == "selector timeout waiting for the Share button"


def test_a_post_with_no_submission_says_none_and_has_an_empty_ref(world):
    world.podcast("cr-base", "Podcast Alpha")
    world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base")
    (e,) = world.tick()["recent_posts"]
    assert e["submission"] == "none" and e["submission_ref"] == ""


def test_a_post_with_a_submission_shows_its_status_and_marketplace_ref(world):
    world.podcast("cr-base", "Podcast Alpha")
    a = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base")
    b = world.env.seed.post("yt1", NOW - timedelta(hours=3), platform="youtube", campaign_id="cr-base")
    c = world.env.seed.post("ig1", NOW - timedelta(hours=4), campaign_id="cr-base")
    world.env.seed.submission(a, "cr-base", status="submitted", ref="mk-ref-77")
    world.env.seed.submission(b, "cr-base", status="expired", ref="mk-ref-88")
    got = {e["id"]: (e["submission"], e["submission_ref"]) for e in world.tick()["recent_posts"]}
    assert got == {a: ("submitted", "mk-ref-77"), b: ("expired", "mk-ref-88"), c: ("none", "")}


def test_a_submission_of_one_post_is_not_shown_on_another_and_posts_are_not_duplicated(world):
    world.podcast("cr-base", "Podcast Alpha")
    a = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base")
    world.env.seed.post("ig1", NOW - timedelta(hours=3), campaign_id="cr-base")
    world.env.seed.submission(a, "cr-base", ref="mk-only-a")
    entries = world.tick()["recent_posts"]
    assert len(entries) == 2 and len({e["id"] for e in entries}) == 2
    assert [e["submission_ref"] for e in entries].count("mk-only-a") == 1


def test_error_and_submission_ref_are_cut_to_at_most_200_characters(world):
    world.podcast("cr-base", "Podcast Alpha")
    pid = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base", status="failed_safe",
                              post_url=None, error="E" * 700)
    world.env.seed.submission(pid, "cr-base", ref="R" * 700)
    (e,) = world.tick()["recent_posts"]
    assert 100 <= len(e["error"]) <= 200 and set(e["error"]) == {"E"}
    assert 100 <= len(e["submission_ref"]) <= 200 and set(e["submission_ref"]) == {"R"}


def test_a_short_error_and_ref_are_not_changed(world):
    world.podcast("cr-base", "Podcast Alpha")
    pid = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base", status="failed_safe",
                              post_url=None, error="E" * 199)
    world.env.seed.submission(pid, "cr-base", ref="R" * 200)
    (e,) = world.tick()["recent_posts"]
    assert e["error"] == "E" * 199 and e["submission_ref"] == "R" * 200


def test_error_and_ref_pass_through_redaction(world):
    world.podcast("cr-base", "Podcast Alpha")
    err = f"login failed Cookie: sessionid={LEAK_SESSION}; csrftoken={LEAK_CSRF} Authorization: Bearer {LEAK_BEARER}"
    pid = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-base", status="failed_safe",
                              post_url=None, error=err)
    world.env.seed.submission(pid, "cr-base", ref=f"ref Authorization: Bearer {LEAK_BEARER}")
    st = world.tick()
    for blob in (dump(st), world.desk.status_file.read_text(encoding="utf-8"), repr(world.desk.publish.calls)):
        for secret in LEAKS:
            assert secret not in blob, f"{secret} leaked"
    assert "login failed" in st["recent_posts"][0]["error"], "the useful part is still reported"


# ================================================================================================================
# text cleaning on every value
# ================================================================================================================
def _plant_em_dashes(world) -> None:
    world.podcast("cr-em", f"Podcast {EM_DASH} Dashed", brief=f"Clip the best part {EM_DASH} add captions")
    world.clips_for_both("cr-em", "a")
    pid = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-em", status="failed_safe",
                              post_url=None, error=f"upload stalled {EM_DASH} retrying")
    world.env.seed.submission(pid, "cr-em", ref=f"mk{EM_DASH}ref")


def test_no_value_of_the_three_sections_contains_an_em_dash(world):
    _plant_em_dashes(world)
    st = world.tick()
    for key in KEYS:
        assert st[key], f"setup: {key} must hold the planted rows"
        assert not [s for s in strings(st[key]) if EM_DASH in s], f"em dash in {key}: {st[key]}"
    assert EM_DASH not in dump(st).replace("\\u2014", EM_DASH)


def test_the_em_dash_is_replaced_not_dropped_so_the_words_survive(world):
    _plant_em_dashes(world)
    st = world.tick()
    assert re.search(r"Podcast\W+Dashed", st["campaigns"][0]["title"])
    assert "Clip the best part" in st["campaigns"][0]["requirements"] and "add captions" in st["campaigns"][0]["requirements"]
    assert "upload stalled" in st["recent_posts"][0]["error"] and "retrying" in st["recent_posts"][0]["error"]


def test_the_written_status_file_and_the_published_copy_have_no_em_dash_either(world):
    _plant_em_dashes(world)
    world.tick()
    on_disk = world.desk.status_file.read_text(encoding="utf-8")
    assert EM_DASH not in on_disk and "\\u2014" not in on_disk
    assert EM_DASH not in repr(world.desk.publish.calls) and "\\u2014" not in repr(world.desk.publish.calls)


def test_free_text_has_no_control_characters(world):
    world.podcast("cr-c", "Podcast Control\x07Chars", brief="Line one\x00 and\x1b[31m line two")
    world.clips_for_both("cr-c", "a")
    pid = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-c", status="failed_safe",
                              post_url=None, error="bad\x00thing\x07happened")
    world.env.seed.submission(pid, "cr-c", ref="ref\x1bX")
    st = world.tick()
    for key in KEYS:
        for s in strings(st[key]):
            bad = [ch for ch in s if unicodedata.category(ch) == "Cc" and ch not in "\n\t"]
            assert not bad, f"control characters {bad!r} in {key}: {s!r}"
    assert "Control" in st["campaigns"][0]["title"] and "happened" in st["recent_posts"][0]["error"]


def test_the_plan_reasons_have_no_em_dash_even_with_a_muted_lane(world):
    world.baseline()
    insert_signature(world.env.conn, "abcdef123456", lane="post:instagram", status="fixing",
                     muted_at=NOW - timedelta(hours=1))
    world.env.touch_pause()
    for e in world.tick()["post_plan"]:
        assert EM_DASH not in e["reason"]


# ================================================================================================================
# guard: one section failing does not take the tick down
# ================================================================================================================
def _healthy(world) -> dict:
    st = world.tick()
    assert errors_of(st) == [] and all(st[k] for k in KEYS), "setup: every section holds something in a healthy tick"
    return st


def _world_with_everything(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("ig1", NOW - timedelta(hours=5), "cr-base")
    pid = world.env.seed.post("yt1", NOW - timedelta(hours=6), platform="youtube", campaign_id="cr-base")
    world.env.seed.submission(pid, "cr-base")


def test_campaigns_failing_leaves_an_empty_list_an_errors_entry_and_the_rest_intact(world, monkeypatch):
    from autoclip import db

    _world_with_everything(world)
    healthy = _healthy(world)

    def boom(*a, **k):
        raise RuntimeError("flag lookup exploded")

    _patch_everywhere(monkeypatch, db.sound_flag_live, boom)
    st = world.tick()
    assert st["campaigns"] == []
    assert errors_of(st), "the failure becomes an entry in status['errors']"
    assert set(st) == set(healthy), "no other key goes missing"
    # the live sound flag is also consulted when the plan decides which campaigns' clips an account may post
    # (blocked campaigns, spec-req.md section 3), so this lookup failing takes the post plan down with the campaigns
    assert st["post_plan"] == [], "the post plan depends on the same lookup now"
    assert st["recent_posts"] == healthy["recent_posts"], "recent posts do not read the flag"
    assert st["schema"] == 1


def test_recent_posts_failing_leaves_an_empty_list_an_errors_entry_and_the_rest_intact(world):
    _world_with_everything(world)
    healthy = _healthy(world)
    # AD30 keeps posts listed when submissions cannot be read, so break a posts column recent_posts requires.
    world.env.conn.execute("ALTER TABLE posts DROP COLUMN error")
    world.env.conn.commit()
    st = world.tick()
    assert st["recent_posts"] == []
    errs = errors_of(st)
    assert errs, "the failure becomes an entry in status['errors']"
    assert any("recent posts" in str(e) and "error" in str(e) for e in errs), errs
    assert set(st) == set(healthy), "no other key goes missing"
    assert st["post_plan"] == healthy["post_plan"], "post_plan does not read posts.error"
    assert st["campaigns"] == healthy["campaigns"], "campaigns do not read posts.error"
    assert st["schema"] == 1


def test_post_plan_failing_leaves_an_empty_list_an_errors_entry_and_the_rest_intact(world):
    """The plan must read each account's events (challenges and blocks are part of "blocked"), so a broken
    account_events table fails the plan. Campaigns and recent posts do not read that table."""
    _world_with_everything(world)
    healthy = _healthy(world)
    world.env.conn.execute("DROP TABLE account_events")
    world.env.conn.commit()
    st = world.tick()
    assert st["post_plan"] == []
    assert errors_of(st), "the failure becomes an entry in status['errors']"
    assert set(st) == set(healthy), "no other key goes missing"
    assert st["campaigns"] == healthy["campaigns"] and st["recent_posts"] == healthy["recent_posts"]
    assert st["schema"] == 1


def test_a_failing_section_is_still_written_and_published_as_an_empty_list(world, monkeypatch):
    from autoclip import db

    _world_with_everything(world)
    _patch_everywhere(monkeypatch, db.sound_flag_live, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    # the flag lookup also feeds the post plan (blocked campaigns), so both sections are empty; recent posts are not
    assert on_disk["campaigns"] == [] and on_disk["post_plan"] == [] and on_disk["recent_posts"]
    assert len(world.desk.publish.calls) == 1


def test_all_three_sections_failing_still_returns_a_status_with_three_empty_lists(world, monkeypatch):
    from autoclip import db

    _world_with_everything(world)

    def boom(*a, **k):
        raise RuntimeError("down")

    _patch_everywhere(monkeypatch, db.sound_flag_live, boom)  # campaigns (and, with blocked campaigns, the plan too)
    world.env.conn.execute("DROP TABLE account_events")  # post_plan: blocks and challenges (fails on its own)
    # AD30 keeps posts listed when submissions cannot be read, so break a posts column recent_posts requires.
    world.env.conn.execute("ALTER TABLE posts DROP COLUMN error")  # recent_posts: error text column
    world.env.conn.commit()
    st = world.tick()
    assert isinstance(st, dict) and all(st[k] == [] for k in KEYS)
    errs = errors_of(st)
    assert len(errs) >= 1
    assert any("recent posts" in str(e) for e in errs), errs
    assert world.desk.status_file.exists()


def test_commands_still_run_while_a_section_fails(world, monkeypatch):
    from autoclip import db

    _world_with_everything(world)
    _patch_everywhere(monkeypatch, db.sound_flag_live, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    world.desk.send({"id": "g-1", "action": "clean", "args": []})
    st = world.tick()
    assert world.desk.runner.actions == ["clean"] and st["campaigns"] == []


# ================================================================================================================
# format_status
# ================================================================================================================
def fmt(st: dict) -> str:
    from autoclip import remote

    return remote.format_status(st, now=NOW)


def lines_of(text: str) -> list[str]:
    return text.splitlines()


def overlay(world, **sections) -> dict:
    st = dict(world.tick())
    st.update(sections)
    return st


def plan_entry(account, action, clip="", campaign="", reason="", platform="instagram", active=True):
    return {"account": account, "platform": platform, "active": active, "action": action, "reason": reason,
            "clip": clip, "campaign": campaign}


def test_the_summary_has_the_three_sections_after_the_clips_line_in_order(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("ig1", NOW - timedelta(hours=5), "cr-base")
    out = lines_of(fmt(world.tick()))
    heads = {h: [i for i, ln in enumerate(out) if ln.strip() == h or ln.startswith(h)] for h in
             ("clips:", "post plan:", "campaigns:", "recent posts:")}
    for h, idx in heads.items():
        assert idx, f"{h!r} missing from:\n" + "\n".join(out)
    clips_at = heads["clips:"][0]
    assert clips_at < heads["post plan:"][0] < heads["campaigns:"][0] < heads["recent posts:"][0]


def test_post_plan_lines_for_would_post_and_skip(world):
    st = overlay(world, post_plan=[
        plan_entry("ig1", "would_post", clip=42, campaign="Podcast Alpha"),
        plan_entry("yt1", "skip", reason="daily cap reached", platform="youtube"),
    ], campaigns=[], recent_posts=[])
    out = lines_of(fmt(st))
    assert "  ig1: would post 42 (Podcast Alpha)" in out
    assert "  yt1: skip, daily cap reached" in out
    at = out.index(next(ln for ln in out if ln.startswith("post plan:")))
    assert out[at + 1] == "  ig1: would post 42 (Podcast Alpha)" and out[at + 2] == "  yt1: skip, daily cap reached"


def test_campaign_lines_show_title_status_counts_and_requires_sound(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=[
        {"id": "c1", "title": "Podcast Alpha", "niche": "", "status": "picked", "platforms": ["instagram"],
         "requires_sound": False, "ready": 3, "posted": 2, "posts": 5, "requirements": "x"},
        {"id": "c2", "title": "Podcast Beta", "niche": "", "status": "joined", "platforms": ["youtube"],
         "requires_sound": True, "ready": 0, "posted": 11, "posts": 12, "requirements": ""},
    ])
    out = lines_of(fmt(st))
    assert "  Podcast Alpha [picked] ready 3, posted 2" in out
    assert "  Podcast Beta [joined] ready 0, posted 11, requires sound" in out
    at = out.index(next(ln for ln in out if ln.startswith("campaigns:")))
    assert out[at + 1].startswith("  Podcast Alpha") and out[at + 2].startswith("  Podcast Beta")


def test_recent_post_lines_with_and_without_ref_and_url(world):
    base = {"campaign": "Podcast Alpha", "platform": "instagram", "error": ""}
    st = overlay(world, post_plan=[], campaigns=[], recent_posts=[
        dict(base, id=3, account="ig1", status="published", url="https://www.instagram.com/reel/ABC/",
             posted_at="2026-12-01T11:00:00+00:00", submission="submitted", submission_ref="mk-ref-1"),
        dict(base, id=2, account="yt1", status="failed_safe", url="", posted_at="2026-12-01T10:00:00+00:00",
             submission="none", submission_ref=""),
        dict(base, id=1, account="ig1", status="published", url="https://www.instagram.com/reel/XYZ/",
             posted_at="2026-12-01T09:00:00+00:00", submission="expired", submission_ref=""),
        dict(base, id=0, account="ig1", status="published", url="", posted_at="2026-12-01T08:00:00+00:00",
             submission="pending", submission_ref="mk-ref-0"),
    ])
    out = lines_of(fmt(st))
    assert ("  2026-12-01T11:00:00+00:00 ig1 published, submission submitted (mk-ref-1) "
            "https://www.instagram.com/reel/ABC/") in out
    assert "  2026-12-01T10:00:00+00:00 yt1 failed_safe, submission none" in out
    assert "  2026-12-01T09:00:00+00:00 ig1 published, submission expired https://www.instagram.com/reel/XYZ/" in out
    assert "  2026-12-01T08:00:00+00:00 ig1 published, submission pending (mk-ref-0)" in out
    at = out.index(next(ln for ln in out if ln.startswith("recent posts:")))
    assert [ln.split()[0] for ln in out[at + 1:at + 5]] == ["2026-12-01T11:00:00+00:00", "2026-12-01T10:00:00+00:00",
                                                           "2026-12-01T09:00:00+00:00", "2026-12-01T08:00:00+00:00"]


def test_the_summary_of_a_real_tick_names_what_the_status_holds(world):
    world.baseline()
    pid = world.published("ig1", NOW - timedelta(hours=30), "cr-base", post_url="https://www.instagram.com/reel/REAL1/")
    world.env.seed.submission(pid, "cr-base", status="submitted", ref="mk-real-9")
    st = world.tick()
    text = lines_of(fmt(st))
    for e in st["post_plan"]:
        want = (f"  {e['account']}: would post {e['clip']} ({e['campaign']})" if e["action"] == "would_post"
                else f"  {e['account']}: skip, {e['reason']}")
        assert want in text, f"{want!r} missing from the summary"
    assert any(e["action"] == "would_post" for e in st["post_plan"]), "setup: someone would post"
    assert any(ln.startswith("  ig_off: skip, ") for ln in text)
    assert any("Podcast Alpha" in ln and "contentrewards" in ln.lower() and "picked" in ln
               and "ready 2, posted 1" in ln for ln in text), text
    assert any("ig1 published, submission submitted (mk-real-9) https://www.instagram.com/reel/REAL1/" in ln
               for ln in text)


def test_a_status_without_the_three_keys_formats_with_none_of_the_three_sections(world):
    world.baseline()
    old = {k: v for k, v in world.tick().items() if k not in KEYS and k not in OLD_STATUS_ONLY}
    text = fmt(old)
    for header in ("post plan:", "campaigns:", "recent posts:"):
        assert header not in text, f"{header!r} must not appear for an older PC's status:\n{text}"
    assert "clips:" in text, "setup: the old summary still has its clips line"


def test_an_older_status_formats_exactly_as_the_new_summary_minus_the_added_sections(world):
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("ig1", NOW - timedelta(hours=5), "cr-base")
    full = world.tick()
    old = {k: v for k, v in full.items() if k not in KEYS and k not in OLD_STATUS_ONLY}
    old_lines, new_lines = lines_of(fmt(old)), lines_of(fmt(full))
    added = [ln for ln in new_lines if ln not in old_lines]
    assert added, "the new summary adds lines"
    assert [ln for ln in new_lines if ln in old_lines] == old_lines, \
        "every old line is still there, in order, and nothing else of the old summary changed"
    assert fmt(old) == fmt(dict(old)), "formatting is deterministic"


def test_a_status_with_only_some_of_the_keys_does_not_crash_and_shows_only_those(world):
    world.baseline()
    full = world.tick()
    part = {k: v for k, v in full.items() if k != "campaigns"}
    text = fmt(part)
    assert "post plan:" in text and "recent posts:" in text and "campaigns:" not in text
