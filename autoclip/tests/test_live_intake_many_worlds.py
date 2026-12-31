"""Two generated-world model-checking tests for LI1 to LI5 (fixed seeds).

Each test builds a randomized world of nine accounts across three platforms,
multiple campaigns (Content Rewards and Clipster), posts/clips in randomized
orders, and random-time events (page changes, external DB connection writes,
upload delays, clock advances, small backward clock jumps, restarts, and
interleaved passes).

After every pass, actual state is checked against a small reference model
written strictly from rules LI1 to LI5. On any mismatch, a delta-debugging
shrinker minimizes the event sequence and prints the shortest failing story.
"""
from __future__ import annotations

import dataclasses
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from autoclip import campaignstatus as cs
from autoclip import config, db, loop
from autoclip.submit import window as windowmod
from conftest import Env, Seeder, iso, make_campaign
from live_intake_kit import (
    CID_A,
    CID_B,
    CID_C,
    CID_OTHER_PAGE,
    FAR_END,
    NOW,
    CampaignPageServer,
    LiveIntakeWorld,
    RecordingPoliteClient,
    install_loopback_only_guards,
)
from loopclock import FakeClock
from loopkit import pick_campaign
from selfimprovekit import needs_you_text
from test_live_intake_many_changes import _apply_external_mutation, _reopen_external
from test_live_intake_many_orders import (
    CID_CLIPSTER,
    CID_D,
    MultiCampaignBrowser,
    _all_post_urls,
    _failure_counts,
    _insert_published_post,
    _install_fake_clipster,
    _sub_row,
    nine_accounts,
)

SCRIPTS_CAMPAIGN_STATUS = True

UTC = timezone.utc

SEED_POSTING_WORLD = 202612281
SEED_SUBMIT_WORLD = 202612282


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    return install_loopback_only_guards(monkeypatch)


@pytest.fixture(scope="module")
def shared_server():
    srv = CampaignPageServer(FakeClock(NOW)).start()
    try:
        yield srv
    finally:
        if srv._httpd is not None:
            srv._httpd.server_close()
            srv._httpd = None


def _reset_server(server: CampaignPageServer, clock: FakeClock) -> None:
    server.clock = clock
    with server._lock:
        server._routes.clear()
        server.hits.clear()


def _format_story(events: list[tuple[Any, ...]]) -> str:
    lines = [f"  {i + 1:2d}. {ev}" for i, ev in enumerate(events)]
    return "\n".join(lines)


def _shrink_story(
    events: list[tuple[Any, ...]],
    check_fn: Callable[[list[tuple[Any, ...]]], str | None],
) -> tuple[list[tuple[Any, ...]], str]:
    """Find a 1-minimal shortest failing event story by prefix binary search + deletion."""
    err = check_fn(events)
    assert err is not None

    # Step 1: binary search for shortest failing prefix.
    lo, hi = 1, len(events)
    best = list(events)
    best_err = err
    while lo < hi:
        mid = (lo + hi) // 2
        cand = events[:mid]
        e = check_fn(cand)
        if e is not None:
            best = cand
            best_err = e
            hi = mid
        else:
            lo = mid + 1

    # Step 2: 1-minimal subset deletion (drop any unnecessary earlier event).
    changed = True
    budget = 35
    while changed and len(best) > 1 and budget > 0:
        changed = False
        for i in range(len(best)):
            cand = best[:i] + best[i + 1 :]
            if not cand:
                continue
            if budget <= 0:
                break
            budget -= 1
            try:
                e = check_fn(cand)
            except Exception:
                continue
            if e is not None:
                best = cand
                best_err = e
                changed = True
                break
    return best, best_err


# =============================================================================
# Generated World 1: Posting, live checks, outages, external DB writes, LI4 gate
# =============================================================================


@dataclasses.dataclass
class _PostModelCampaign:
    cid: str
    source: str
    score: float
    status: str = "joined"
    ends_at: datetime = dataclasses.field(
        default_factory=lambda: datetime.fromisoformat(FAR_END)
    )
    paused_flag_ts: datetime | None = None
    latest_acc: bool | None = None
    latest_ts: datetime | None = None
    outage_f: datetime | None = None
    outage_noticed: bool = False
    live_page: str = "open"
    ready_clips: dict[str, list[str]] = dataclasses.field(
        default_factory=lambda: {"instagram": [], "youtube": [], "tiktok": []}
    )

    def store_says_closed(self, now: datetime) -> bool:
        if self.status not in ("joined", "open", "picked"):
            return True
        if self.ends_at <= now:
            return True
        if self.source == "contentrewards":
            if self.latest_acc is False:
                return True
            if self.status == "joined" and self.paused_flag_ts is not None:
                if self.latest_acc is not True or self.latest_ts is None or self.latest_ts < self.paused_flag_ts:
                    return True
        return False

    def in_outage_backoff(self, now: datetime) -> bool:
        if self.outage_f is None:
            return False
        delta = (now - self.outage_f).total_seconds()
        return 0.0 <= delta < 15.0 * 60.0


def _generate_posting_story(seed: int) -> list[tuple[Any, ...]]:
    rng = random.Random(seed)
    cids_cr = [CID_A, CID_B, CID_C, CID_D]
    all_cids = cids_cr + [CID_CLIPSTER]
    accounts = ["ig1", "ig2", "ig3", "yt1", "yt2", "yt3", "tt1", "tt2", "tt3"]
    page_modes = ["open", "closed", "http_503", "signin", "wrong_campaign"]
    ext_mutations = [
        "campaign_status_paused",
        "ended_past",
        "not_joined_new",
        "not_joined_gated",
        "not_joined_done",
        "stored_reading_closed",
        "paused_flag",
    ]
    delays = [0, 5, 14, 15, 16, 20]

    events: list[tuple[Any, ...]] = []
    # Guarantee coverage of every key scenario early, then randomized exploration.
    events.append(("set_page", CID_A, "http_503"))
    events.append(("post_pass", "ig1", 0, None))
    events.append(("advance", 300))
    events.append(("post_pass", "yt1", 0, None))
    events.append(("advance", 600))
    events.append(("set_page", CID_A, "open"))
    events.append(("post_pass", "tt1", 16, ("page_close", CID_A)))
    events.append(("advance", 1200))
    events.append(("set_page", CID_A, "open"))
    events.append(("ext_reopen", CID_A))
    events.append(("set_wait", "w1", "ig2", CID_B, True))
    events.append(("post_pass", "ig1", 0, None))
    events.append(("set_wait", "w1", "ig2", CID_B, False))
    events.append(("restart",))
    events.append(("post_pass", "ig1", 0, None))

    for step in range(40):
        roll = rng.random()
        if roll < 0.20:
            events.append(("set_page", rng.choice(cids_cr), rng.choice(page_modes)))
        elif roll < 0.34:
            cid = rng.choice(cids_cr)
            if rng.random() < 0.45:
                events.append(("ext_reopen", cid))
            else:
                events.append(("ext_mutate", cid, rng.choice(ext_mutations)))
        elif roll < 0.44:
            events.append(("advance", rng.choice([5, 15, 16, 60, 300, 900, 1200])))
        elif roll < 0.50:
            events.append(("step_back", rng.choice([2, 10, 45])))
        elif roll < 0.56:
            events.append(("restart",))
        elif roll < 0.64:
            events.append(
                ("set_wait", f"w{step % 2}", rng.choice(["ig2", "ig3", "yt2"]), rng.choice(cids_cr), rng.choice([True, False]))
            )
        else:
            acct = rng.choice(accounts)
            delay = rng.choice(delays)
            mid: tuple[Any, ...] | None = None
            if rng.random() < 0.35:
                mcid = rng.choice(cids_cr)
                if rng.random() < 0.5:
                    mid = ("page_close", mcid)
                else:
                    mid = ("ext_mutate", mcid, rng.choice(ext_mutations))
            events.append(("post_pass", acct, delay, mid))
    return events


def _run_posting_story(
    events: list[tuple[Any, ...]],
    make_env,
    tmp_path: Path,
    monkeypatch,
    marketplace_page,
    server: CampaignPageServer,
    run_id: str,
) -> tuple[str | None, dict[str, int]]:
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(server, clock)
    inactive = {"ig3", "tt3"}
    accts = nine_accounts(NOW, inactive_ids=inactive)
    plat_by_acct = {a["id"]: a["platform"] for a in accts}
    env = make_env(accounts=accts, home_name=f"pw-{run_id}")
    marketplace_page("Submitted")
    _install_fake_clipster(monkeypatch, [])

    def _make_world(cur_env: Env) -> LiveIntakeWorld:
        client = RecordingPoliteClient(server_port=server.port)
        return LiveIntakeWorld(cur_env, tmp_path / f"pw-{run_id}", server, clock, client, monkeypatch)

    world = _make_world(env)
    (tmp_path / f"pw-{run_id}").mkdir(parents=True, exist_ok=True)

    # Seed 5 campaigns (4 CR + 1 clipster) with randomized-style distinct scores and ample clips.
    camp_specs = [
        (CID_A, "contentrewards", 10.0),
        (CID_B, "contentrewards", 9.0),
        (CID_C, "contentrewards", 8.0),
        (CID_D, "contentrewards", 7.0),
        (CID_CLIPSTER, "clipster", 6.0),
    ]
    model_camps: dict[str, _PostModelCampaign] = {}
    for cid, src, score in camp_specs:
        if src == "clipster":
            world.campaign(cid, f"Camp {cid[:4]}", score, source="clipster", url=f"https://www.clipster.com/c/{cid}")
        else:
            world.campaign(cid, f"Camp {cid[:4]}", score)
            server.set_open(cid)
        mc = _PostModelCampaign(cid=cid, source=src, score=score)
        for plat in ("instagram", "youtube", "tiktok"):
            for k in range(4):
                clip_id = world.clip(cid, f"{cid[:4]}-{plat[:2]}-{k}", score=score * 10.0 - k * 0.1, platform=plat)
                mc.ready_clips[plat].append(clip_id)
        model_camps[cid] = mc

    waits: dict[str, tuple[int, str, datetime]] = {}  # wait_key -> (post_id, acct, posted_at)
    stats = {
        "cr_publishes": 0,
        "clipster_publishes": 0,
        "mid_upload_aborts": 0,
        "li4_blocks": 0,
        "outage_skips": 0,
        "outage_recoveries": 0,
        "restarts": 0,
        "step_backs": 0,
    }

    def _apply_server_mode(cid: str, mode: str) -> None:
        if mode == "open":
            server.set_open(cid)
        elif mode == "closed":
            server.set_closed(cid, status_line="Currently not accepting submissions")
        elif mode == "http_503":
            server.set_http_error(cid, code=503)
        elif mode == "signin":
            server.set_signin(cid)
        elif mode == "wrong_campaign":
            server.set_wrong_campaign(cid, other_cid=CID_OTHER_PAGE)
        model_camps[cid].live_page = mode

    def _apply_model_ext_mutate(cid: str, mut: str, ts: datetime) -> None:
        _apply_external_mutation(env.cfg, cid, mut, ts)
        mc = model_camps[cid]
        if mut == "paused_flag":
            mc.paused_flag_ts = ts + timedelta(milliseconds=1)
        elif mut == "campaign_status_paused":
            mc.status = "paused"
        elif mut == "ended_past":
            mc.ends_at = ts - timedelta(minutes=5)
        elif mut == "not_joined_new":
            mc.status = "new"
        elif mut == "not_joined_gated":
            mc.status = "gated"
        elif mut == "not_joined_done":
            mc.status = "done"
        elif mut == "stored_reading_closed":
            mc.latest_acc = False
            mc.latest_ts = ts

    def _apply_model_reopen(cid: str, ts: datetime) -> None:
        _reopen_external(env.cfg, cid, ts)
        mc = model_camps[cid]
        mc.status = "joined"
        mc.ends_at = datetime.fromisoformat(FAR_END)
        mc.paused_flag_ts = None
        mc.latest_acc = True
        mc.latest_ts = ts

    try:
        for step_idx, ev in enumerate(events):
            kind = ev[0]
            if kind == "set_page":
                _, cid, mode = ev
                _apply_server_mode(cid, mode)
            elif kind == "ext_mutate":
                _, cid, mut = ev
                _apply_model_ext_mutate(cid, mut, clock.now())
            elif kind == "ext_reopen":
                _, cid = ev
                _apply_model_reopen(cid, clock.now())
            elif kind == "advance":
                clock.advance(timedelta(seconds=int(ev[1])))
            elif kind == "step_back":
                clock.set(clock.now() - timedelta(seconds=int(ev[1])))
                stats["step_backs"] += 1
            elif kind == "restart":
                world.client.close()
                env.conn.close()
                cfg2 = config.load()
                conn2 = db.connect(cfg2)
                seed2 = Seeder(conn2)
                seed2._n = env.seed._n + 100
                seed2._campaigns = set(env.seed._campaigns)
                seed2._sources = set(env.seed._sources)
                seed2.clip_ids = dict(env.seed.clip_ids)
                env = Env(home=env.home, cfg=cfg2, conn=conn2, seed=seed2)
                world = _make_world(env)
                stats["restarts"] += 1
            elif kind == "set_wait":
                _, wkey, wacct, wcid, enable = ev
                if enable and wkey not in waits:
                    pat = clock.now() - timedelta(minutes=20)
                    pid = _insert_published_post(
                        env,
                        account_id=wacct,
                        platform=plat_by_acct[wacct],
                        campaign_id=wcid,
                        posted_at=pat,
                        token=f"W{run_id}_{step_idx}",
                    )
                    row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
                    windowmod.note_intake_hold(env.conn, row, "Submissions closed", clock.now() - timedelta(minutes=1))
                    waits[wkey] = (pid, wacct, pat)
                elif not enable and wkey in waits:
                    pid, _wa, _pat = waits.pop(wkey)
                    windowmod.clear_intake_hold(env.conn, pid)
                    env.seed.submission(pid, CID_B, status="submitted", ref="mk-done")
            elif kind == "post_pass":
                _, acct, delay_s, mid = ev
                now_before = clock.now()
                hits_before = {cid: len(server.hits_for(cid)) for cid in model_camps}
                latest_before = {cid: cs.latest(env.conn, cid) for cid in model_camps if model_camps[cid].source == "contentrewards"}
                clicks_before = len(world.publish_clicks)
                entries_before = len(world.upload_entries)
                posts_before = world.posted_campaigns()

                world.upload_duration_s = float(delay_s)
                mid_applied: list[bool] = []

                if mid is not None:
                    def _hook(m=mid) -> None:
                        mid_applied.append(True)
                        if m[0] == "page_close":
                            _apply_server_mode(m[1], "closed")
                        elif m[0] == "ext_mutate":
                            _apply_model_ext_mutate(m[1], m[2], clock.now())
                    world.before_publish_hook = _hook
                else:
                    world.before_publish_hook = None

                # Snapshot whether an active LI4 wait holds before pass.
                active_li4_wait = any(
                    (wacct not in inactive) and (now_before <= pat + timedelta(minutes=30))
                    for _pid, wacct, pat in waits.values()
                )
                # Snapshot which CR campaigns were in LI2 outage backoff at now_before.
                in_backoff_before = {
                    cid for cid, mc in model_camps.items()
                    if mc.source == "contentrewards" and mc.in_outage_backoff(now_before)
                }

                world.post_stage(acct)
                world.before_publish_hook = None
                world.upload_duration_s = 0.0

                new_clicks = world.publish_clicks[clicks_before:]
                new_entries = world.upload_entries[entries_before:]
                new_posts = world.posted_campaigns()[len(posts_before):]
                now_after = clock.now()

                # Check M-LI4: active intake wait inside 30m deadline MUST block any upload.
                if active_li4_wait:
                    if new_entries or new_clicks:
                        return ((
                            f"Step {step_idx} ({ev}): LI4 violation: upload/publish started "
                            f"while active intake wait was inside 30m deadline"
                        ), stats)
                    stats["li4_blocks"] += 1

                # Check M-INACT: inactive account never uploads.
                if acct in inactive and (new_entries or new_clicks):
                    return (f"Step {step_idx} ({ev}): inactive account {acct} started an upload", stats)

                # Check M-LI2-BACKOFF: no HTTP request for any campaign inside [0, 15m) outage backoff.
                for cid in in_backoff_before:
                    if len(server.hits_for(cid)) > hits_before[cid]:
                        return ((
                            f"Step {step_idx} ({ev}): LI2 violation: campaign {cid} was hit during "
                            f"15-minute outage backoff (f={model_camps[cid].outage_f}, now={now_before})"
                        ), stats)
                    stats["outage_skips"] += 1

                # Check M-LI2-NO-OVERWRITE & update model readings/outages from actual server hits.
                for cid, mc in model_camps.items():
                    if mc.source != "contentrewards":
                        continue
                    new_hits = server.hits_for(cid)[hits_before[cid]:]
                    actual_latest = cs.latest(env.conn, cid)
                    if new_hits:
                        last_mode = new_hits[-1].mode
                        if last_mode in ("http_503", "signin", "wrong_campaign"):
                            # LI2: failed/unknown read MUST NOT overwrite latest(c).
                            prev = latest_before[cid]
                            if (prev is None) != (actual_latest is None) or (
                                prev is not None and actual_latest is not None
                                and (prev.accepting, prev.reason, prev.ts)
                                != (actual_latest.accepting, actual_latest.reason, actual_latest.ts)
                            ):
                                return ((
                                    f"Step {step_idx} ({ev}): LI2 violation: unknown read ({last_mode}) "
                                    f"overwrote latest({cid}) from {prev} to {actual_latest}"
                                ), stats)
                            mc.outage_f = new_hits[-1].clock_ts
                        elif last_mode == "html":
                            if mc.outage_f is not None:
                                stats["outage_recoveries"] += 1
                            mc.outage_f = None
                            if actual_latest is not None:
                                mc.latest_acc = actual_latest.accepting
                                mc.latest_ts = actual_latest.ts

                # Check M-LI2-STEPBACK: if clock stepped back before f (now < f) and campaign was
                # open on server, no LI4 wait, account active, and campaign had no store closure,
                # check that outage backoff did NOT trap it when it was the top candidate!
                if (
                    acct not in inactive
                    and not active_li4_wait
                    and not new_clicks
                    and not new_entries
                ):
                    top_cid = CID_A
                    mc_a = model_camps[top_cid]
                    if (
                        mc_a.outage_f is not None
                        and now_before < mc_a.outage_f
                        and mc_a.live_page == "open"
                        and not mc_a.store_says_closed(now_before)
                        and mc_a.ready_clips[plat_by_acct[acct]]
                        and len(server.hits_for(top_cid)) == hits_before[top_cid]
                    ):
                        # Only flag if not blocked by machine/account post gap.
                        res_check = cs.check_posting_intake(
                            env.conn, env.cfg, db.get_campaign(env.conn, top_cid), now_before
                        )
                        if res_check is not None and len(server.hits_for(top_cid)) == hits_before[top_cid]:
                            return ((
                                f"Step {step_idx} ({ev}): LI2 clock-stepback violation: "
                                f"now={now_before} < f={mc_a.outage_f} held without re-reading"
                            ), stats)

                # Check M-STORE & M-LI1-FRESH for every publish click.
                if new_clicks:
                    if not new_posts:
                        return (f"Step {step_idx} ({ev}): publish click occurred without a published post row", stats)
                    pub_cid = new_posts[-1]
                    click = new_clicks[-1]
                    mc_pub = model_camps[pub_cid]
                    # Sync model latest from DB only for readings taken by the real read_public at click time.
                    if mc_pub.store_says_closed(click.ts):
                        return ((
                            f"Step {step_idx} ({ev}): STORE SAFETY VIOLATION: published into {pub_cid} "
                            f"at {click.ts} while store says closed (status={mc_pub.status}, "
                            f"ends_at={mc_pub.ends_at}, paused_flag_ts={mc_pub.paused_flag_ts}, "
                            f"latest=({mc_pub.latest_acc}, {mc_pub.latest_ts}))"
                        ), stats)
                    if mc_pub.source == "contentrewards":
                        actual_latest = cs.latest(env.conn, pub_cid)
                        if actual_latest is None or not actual_latest.accepting:
                            return ((
                                f"Step {step_idx} ({ev}): LI1 violation: CR publish into {pub_cid} "
                                f"without accepting observation (latest={actual_latest})"
                            ), stats)
                        age_s = (click.ts - actual_latest.ts).total_seconds()
                        if age_s < 0.0 or age_s > 15.0:
                            return ((
                                f"Step {step_idx} ({ev}): LI1 freshness violation: publish into {pub_cid} "
                                f"used observation age {age_s}s (must be in [0, 15])"
                            ), stats)
                        stats["cr_publishes"] += 1
                    else:
                        stats["clipster_publishes"] += 1
                    # Remove consumed clip from model ready list.
                    plat = plat_by_acct[acct]
                    mc_pub.ready_clips[plat] = [
                        c for c in mc_pub.ready_clips[plat] if world.clip_status(c) == "ready"
                    ]
                elif new_entries:
                    stats["mid_upload_aborts"] += 1

                # Check M-READY-NO-FAIL: zero fix_signatures and zero account_events.
                snap = world.failure_snapshot()
                if snap["fix_signatures"] or snap["account_events"]:
                    return (f"Step {step_idx} ({ev}): unexpected failure/self-heal recorded: {snap}", stats)

        return None, stats
    finally:
        world.client.close()
        env.conn.close()


def test_generated_world_posting_intake_model(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server
):
    """Generated World 1 (fixed seed): accounts, campaigns, live pages, external DB writes,
    delays, clock step-backs, LI4 waits, and restarts checked after every pass against
    a pure LI1/LI2/LI4 model, shrinking any failure to the shortest failing story."""
    events = _generate_posting_story(SEED_POSTING_WORLD)
    run_counter = [0]

    def _check(seq: list[tuple[Any, ...]]) -> str | None:
        run_counter[0] += 1
        err, _ = _run_posting_story(
            seq, make_env, tmp_path, monkeypatch, marketplace_page, shared_server, f"r{run_counter[0]}"
        )
        return err

    err, stats = _run_posting_story(
        events, make_env, tmp_path, monkeypatch, marketplace_page, shared_server, "full"
    )
    if err is not None:
        shortest, short_err = _shrink_story(events, _check)
        pytest.fail(
            f"Generated posting world (seed={SEED_POSTING_WORLD}) failed model check.\n"
            f"Shortest failing story ({len(shortest)} events, shrunk from {len(events)}):\n"
            f"{_format_story(shortest)}\n"
            f"Reason: {short_err}"
        )

    # Non-vacuity: confirm the generated world actually exercised key interactions.
    assert stats["cr_publishes"] >= 1
    assert stats["li4_blocks"] >= 1
    assert stats["restarts"] >= 1


# =============================================================================
# Generated World 2: Submit retries, deadlines, closures, orders, LI3/LI4/LI5
# =============================================================================


@dataclasses.dataclass
class _SubModelPost:
    key: str
    pid: int
    account_id: str
    account_active: bool
    campaign_id: str
    source: str
    posted_at: datetime
    post_url: str
    final_status: str | None = None
    hold_next: datetime | None = None
    hold_reason: str | None = None
    expired_noticed: bool = False


def _generate_submit_story(seed: int) -> list[tuple[Any, ...]]:
    rng = random.Random(seed)
    cids_cr = [CID_A, CID_B, CID_C]
    all_cids = cids_cr + [CID_CLIPSTER]
    accounts = ["ig1", "ig2", "ig3", "yt1", "yt2", "yt3", "tt1", "tt2", "tt3"]
    closed_texts = [
        "Currently not accepting submissions",
        "Not accepting clips",
        "No longer accepting posts",
        "Submissions closed",
    ]

    events: list[tuple[Any, ...]] = [
        # Seed mixed initial posts in varied order: open, closed, already-submitted, clipster, inactive.
        ("set_sub_page", CID_A, "open", "Submitted"),
        ("set_sub_page", CID_B, "closed", "Currently not accepting submissions"),
        ("set_sub_page", CID_C, "closed", "Not accepting clips"),
        ("create_post", "p0", "ig1", CID_B, 5, None),
        ("create_post", "p1", "yt1", CID_C, 27, None),
        ("create_post", "p2", "tt1", CID_A, 6, "submitted"),
        ("create_post", "p3", "ig3", CID_A, 4, None),  # inactive account
        ("create_post", "p4", "yt2", CID_CLIPSTER, 95, None),  # no-deadline marketplace
        ("submit_pass",),
        ("submit_pass",),
        ("post_pass", "tt2"),  # must be blocked by LI4 wait on p0/p1!
        ("advance_s", 120),  # +2m: p1 capped at p+29m is due!
        ("set_sub_page", CID_C, "open", "Submitted"),
        ("submit_pass",),
        ("advance_s", 300),  # +5m past submit gap
        ("set_sub_page", CID_B, "open", "Submitted"),
        ("restart",),
        ("submit_pass",),
        # Create a post that will sit behind an open post and expire at >30m!
        ("set_sub_page", CID_B, "closed", "Submissions closed"),
        ("create_post", "p5", "tt2", CID_B, 25, None),
        ("advance_s", 300),
        ("submit_pass",),  # sets hold on p5 at p+25m (now p+30m)
        ("create_post", "p6", "ig2", CID_A, 2, None),
        ("advance_s", 65),  # p5 is now > 30m old, while p6 is fresh open!
        ("submit_pass",),
    ]

    p_seq = 7
    for _ in range(30):
        roll = rng.random()
        if roll < 0.22:
            cid = rng.choice(cids_cr)
            if rng.random() < 0.5:
                events.append(("set_sub_page", cid, "open", "Submitted"))
            else:
                events.append(("set_sub_page", cid, "closed", rng.choice(closed_texts)))
        elif roll < 0.40:
            pk = f"p{p_seq}"
            p_seq += 1
            events.append(
                (
                    "create_post",
                    pk,
                    rng.choice(accounts),
                    rng.choice(all_cids),
                    rng.choice([3, 10, 26, 28, 31]),
                    rng.choice([None, None, None, "submitted", "unknown"]),
                )
            )
        elif roll < 0.58:
            events.append(("advance_s", rng.choice([60, 120, 180, 300, 420])))
        elif roll < 0.64:
            events.append(("step_back_s", rng.choice([5, 20, 40])))
        elif roll < 0.70:
            events.append(("restart",))
        elif roll < 0.78:
            events.append(("post_pass", rng.choice(["ig1", "yt1", "tt1"])))
        else:
            events.append(("submit_pass",))
    return events


def _run_submit_story(
    events: list[tuple[Any, ...]],
    make_env,
    tmp_path: Path,
    monkeypatch,
    server: CampaignPageServer,
    run_id: str,
) -> tuple[str | None, dict[str, int]]:
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(server, clock)
    inactive = {"ig3", "tt3"}
    accts = nine_accounts(NOW, inactive_ids=inactive)
    plat_by_acct = {a["id"]: a["platform"] for a in accts}
    env = make_env(accounts=accts, home_name=f"sw-{run_id}")
    browser = MultiCampaignBrowser(monkeypatch)
    clipster_calls: list[dict[str, Any]] = []
    _install_fake_clipster(monkeypatch, clipster_calls)

    camps: dict[str, Any] = {}
    for cid, src in [
        (CID_A, "contentrewards"),
        (CID_B, "contentrewards"),
        (CID_C, "contentrewards"),
        (CID_CLIPSTER, "clipster"),
    ]:
        url = (
            f"https://www.clipster.com/campaign/{cid}"
            if src == "clipster"
            else f"https://www.contentrewards.com/c/campaigns/{cid}"
        )
        c = make_campaign(
            id=cid,
            source=src,
            url=url,
            title=f"SubCamp {cid[:4]}",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        )
        pick_campaign(env, c, status="joined")
        camps[cid] = c
        if src == "contentrewards":
            browser.set_url(url, text="Submitted", button=True)
            server.set_open(cid)

    # Also seed a ready clip on CID_A for interleaved post_stage checks.
    world_dir = tmp_path / f"sw-{run_id}"
    world_dir.mkdir(parents=True, exist_ok=True)
    client = RecordingPoliteClient(server_port=server.port)
    world = LiveIntakeWorld(env, world_dir, server, clock, client, monkeypatch)
    # Re-apply MultiCampaignBrowser's open_profile hook for submit_stage (LiveIntakeWorld only patches uploaders).
    for plat in ("instagram", "youtube", "tiktok"):
        for k in range(3):
            world.clip(CID_A, f"sw-{plat[:2]}-{k}", score=90.0 - k, platform=plat)

    model_posts: dict[str, _SubModelPost] = {}
    page_mode: dict[str, tuple[str, str]] = {
        CID_A: ("open", "Submitted"),
        CID_B: ("open", "Submitted"),
        CID_C: ("open", "Submitted"),
    }
    stats = {
        "submitted_cr": 0,
        "submitted_clipster": 0,
        "closures": 0,
        "expiries": 0,
        "li4_post_blocks": 0,
        "restarts": 0,
    }

    try:
        for step_idx, ev in enumerate(events):
            kind = ev[0]
            if kind == "set_sub_page":
                _, cid, mode, text = ev
                page_mode[cid] = (mode, text)
                browser.set_url(camps[cid].url, text=text, button=(mode == "open"))
            elif kind == "create_post":
                _, pkey, acct, cid, age_min, pre_status = ev
                if pkey in model_posts:
                    continue
                pat = clock.now() - timedelta(minutes=int(age_min))
                pid = _insert_published_post(
                    env,
                    account_id=acct,
                    platform=plat_by_acct[acct],
                    campaign_id=cid,
                    posted_at=pat,
                    token=f"SW{run_id}_{pkey}",
                    sub_status=pre_status,
                )
                url = _all_post_urls(env.conn)[pid][1]
                model_posts[pkey] = _SubModelPost(
                    key=pkey,
                    pid=pid,
                    account_id=acct,
                    account_active=(acct not in inactive),
                    campaign_id=cid,
                    source=camps[cid].source,
                    posted_at=pat,
                    post_url=url,
                    final_status=pre_status,
                )
            elif kind == "advance_s":
                clock.advance(timedelta(seconds=int(ev[1])))
            elif kind == "step_back_s":
                clock.set(clock.now() - timedelta(seconds=int(ev[1])))
            elif kind == "restart":
                world.client.close()
                env.conn.close()
                cfg2 = config.load()
                conn2 = db.connect(cfg2)
                seed2 = Seeder(conn2)
                seed2._n = env.seed._n + 100
                seed2._campaigns = set(env.seed._campaigns)
                seed2._sources = set(env.seed._sources)
                seed2.clip_ids = dict(env.seed.clip_ids)
                env = Env(home=env.home, cfg=cfg2, conn=conn2, seed=seed2)
                client = RecordingPoliteClient(server_port=server.port)
                world = LiveIntakeWorld(env, world_dir, server, clock, client, monkeypatch)
                stats["restarts"] += 1
            elif kind == "post_pass":
                _, acct = ev
                now_t = clock.now()
                active_wait = any(
                    mp.account_active
                    and mp.final_status is None
                    and mp.hold_next is not None
                    and now_t <= mp.posted_at + timedelta(minutes=30)
                    for mp in model_posts.values()
                )
                entries_before = len(world.upload_entries)
                clicks_before = len(world.publish_clicks)
                world.post_stage(acct)
                if active_wait:
                    if len(world.upload_entries) > entries_before or len(world.publish_clicks) > clicks_before:
                        return ((
                            f"Step {step_idx} ({ev}): LI4 violation: post_stage({acct}) began upload "
                            f"while an active post still had an intake wait inside 30m"
                        ), stats)
                    stats["li4_post_blocks"] += 1
            elif kind == "submit_pass":
                now_t = clock.now()
                urls_before = _all_post_urls(env.conn)
                clicks_before = len(browser.clicks)
                notices_before = needs_you_text(env.cfg)

                out = loop.submit_stage(env.conn, env.cfg, now=now_t)

                urls_after = _all_post_urls(env.conn)
                new_clicks = browser.clicks[clicks_before:]
                notices_after = needs_you_text(env.cfg)

                # M-LI5-NO-DELETE: public posts are never deleted or modified.
                if urls_after != urls_before:
                    return (f"Step {step_idx} ({ev}): LI5 violation: public posts mutated/deleted", stats)

                # M-LI3-NO-DISABLED-CLICK: disabled controls NEVER clicked.
                if any(c["disabled"] for c in new_clicks):
                    return (f"Step {step_idx} ({ev}): LI3 violation: disabled button clicked: {new_clicks}", stats)

                # M-LI4-NO-FAIL: closures never trigger failures/self-heal.
                fc = _failure_counts(env.conn)
                nonzero_kv = [(k, v) for k, v in fc["kv"] if str(v) not in ("0", "")]
                if nonzero_kv or fc["fix_signatures"]:
                    return (f"Step {step_idx} ({ev}): LI4 violation: unexpected failure/self-heal: {fc}", stats)

                # Inspect every tracked post against the model.
                for mp in model_posts.values():
                    rows = env.conn.execute(
                        "SELECT id, status, marketplace_ref FROM submissions WHERE post_id=?",
                        (mp.pid,),
                    ).fetchall()
                    # M-LI5-ONE-SUB: at most one submission row per post.
                    if len(rows) > 1:
                        return (f"Step {step_idx} ({ev}): LI5 violation: duplicate submission rows for post {mp.key} (pid={mp.pid})", stats)
                    sub = dict(rows[0]) if rows else None
                    hold = windowmod.intake_hold(env.conn, mp.pid)

                    # Already-final posts must never change or duplicate owner notice.
                    if mp.final_status is not None:
                        if sub is None or sub["status"] != mp.final_status:
                            return ((
                                f"Step {step_idx} ({ev}): LI5 violation: final post {mp.key} "
                                f"changed from {mp.final_status} to {sub}"
                            ), stats)
                        if mp.expired_noticed:
                            cnt_before = notices_before.count(f"Post {mp.pid} ")
                            cnt_after = notices_after.count(f"Post {mp.pid} ")
                            if cnt_after > cnt_before:
                                return (f"Step {step_idx} ({ev}): LI5 violation: duplicate owner notice for expired post {mp.key}", stats)
                        continue

                    # Inactive account posts are never submitted by submit_stage.
                    if not mp.account_active:
                        if sub is not None and sub["status"] == "submitted":
                            return (f"Step {step_idx} ({ev}): inactive account post {mp.key} was submitted: {sub}", stats)
                        continue

                    # Non-deadline marketplace (clipster) is NEVER expired.
                    if mp.source == "clipster":
                        if sub is not None and sub["status"] == "expired":
                            return (f"Step {step_idx} ({ev}): clipster post {mp.key} (no deadline) was expired", stats)
                        if sub is not None and sub["status"] == "submitted":
                            mp.final_status = "submitted"
                            stats["submitted_clipster"] += 1
                        continue

                    # Content Rewards post without prior final row:
                    past_deadline = now_t > mp.posted_at + timedelta(minutes=30)
                    if past_deadline:
                        # LI5: must NEVER be submitted past p + 30m!
                        if sub is not None and sub["status"] == "submitted":
                            return ((
                                f"Step {step_idx} ({ev}): LI5 violation: CR post {mp.key} submitted "
                                f"past 30m deadline (p={mp.posted_at}, now={now_t})"
                            ), stats)
                        # If it had an outstanding intake wait, it MUST expire in this pass with 1 row + 1 notice!
                        if mp.hold_next is not None:
                            if sub is None or sub["status"] != "expired":
                                return ((
                                    f"Step {step_idx} ({ev}): LI5/order violation: expired waiting post "
                                    f"{mp.key} (pid={mp.pid}, p={mp.posted_at}, now={now_t}) was NOT "
                                    f"expired in this submit_stage pass (got sub={sub}, pass_out={out})"
                                ), stats)
                            ref_low = (sub["marketplace_ref"] or "").lower()
                            if (mp.hold_reason or "").lower() not in ref_low or "30" not in ref_low:
                                return (f"Step {step_idx} ({ev}): LI5 violation: expired ref missing reason/30m: {sub}", stats)
                            if f"Post {mp.pid} " not in notices_after:
                                return (f"Step {step_idx} ({ev}): LI5 violation: missing post-specific notice for {mp.key}", stats)
                            mp.final_status = "expired"
                            mp.expired_noticed = True
                            stats["expiries"] += 1
                        elif sub is not None and sub["status"] == "expired":
                            mp.final_status = "expired"
                            stats["expiries"] += 1
                    else:
                        # Inside 30m deadline:
                        if sub is not None and sub["status"] == "submitted":
                            # If it had an unreached hold, it must NOT have been submitted early!
                            if mp.hold_next is not None and now_t < mp.hold_next:
                                return ((
                                    f"Step {step_idx} ({ev}): LI4 violation: post {mp.key} submitted "
                                    f"before next_check ({now_t} < {mp.hold_next})"
                                ), stats)
                            if hold is not None:
                                return (f"Step {step_idx} ({ev}): LI4 violation: intake hold not cleared after submit for {mp.key}", stats)
                            mp.final_status = "submitted"
                            mp.hold_next = None
                            mp.hold_reason = None
                            stats["submitted_cr"] += 1
                        else:
                            # Check if this post received campaign_not_accepting in this pass.
                            hit = [r for r in out if r.get("post") == mp.pid]
                            if hit and hit[0].get("status") == "campaign_not_accepting":
                                if sub is not None:
                                    return (f"Step {step_idx} ({ev}): LI4 violation: closure wrote submission row {sub}", stats)
                                cap = mp.posted_at + timedelta(minutes=29)
                                expected_next = (
                                    min(now_t + timedelta(minutes=3), cap)
                                    if now_t < cap
                                    else now_t + timedelta(minutes=3)
                                )
                                if hold is None or hold[0] != expected_next:
                                    return ((
                                        f"Step {step_idx} ({ev}): LI4 violation: wrong next_check for {mp.key}: "
                                        f"expected {expected_next}, got {hold}"
                                    ), stats)
                                mp.hold_next = hold[0]
                                mp.hold_reason = hold[1]
                                stats["closures"] += 1

        return None, stats
    finally:
        world.client.close()
        env.conn.close()


def test_generated_world_submit_retry_deadline_model(
    make_env, tmp_path, monkeypatch, shared_server
):
    """Generated World 2 (fixed seed): nine accounts, four campaigns (3 CR + 1 Clipster),
    mixed posts in random orders, closures, reopenings, expiries, clock step-backs,
    restarts, and interleaved post_stage checks verified after every pass against a pure
    LI3/LI4/LI5 model, shrinking any failure to the shortest failing story."""
    events = _generate_submit_story(SEED_SUBMIT_WORLD)
    run_counter = [0]

    def _check(seq: list[tuple[Any, ...]]) -> str | None:
        run_counter[0] += 1
        err, _ = _run_submit_story(
            seq, make_env, tmp_path, monkeypatch, shared_server, f"s{run_counter[0]}"
        )
        return err

    err, stats = _run_submit_story(
        events, make_env, tmp_path, monkeypatch, shared_server, "full"
    )
    if err is not None:
        shortest, short_err = _shrink_story(events, _check)
        pytest.fail(
            f"Generated submit world (seed={SEED_SUBMIT_WORLD}) failed model check.\n"
            f"Shortest failing story ({len(shortest)} events, shrunk from {len(events)}):\n"
            f"{_format_story(shortest)}\n"
            f"Reason: {short_err}"
        )

    assert stats["submitted_cr"] >= 1
    assert stats["closures"] >= 1
    assert stats["li4_post_blocks"] >= 1
    assert stats["restarts"] >= 1
