"""The clip buffer is judged per account lane, and a full buffer never stops fetching (spec only).

Public surface used:
  autoclip.loop.clip_allowed(conn, cfg, campaign, now=None) -> bool
  autoclip.loop.pick_heavy_job(conn, cfg, now) -> ("clip", (source, campaign)) | ("fetch", campaign) | None
  autoclip.loop.heavy_job(cfg) -> str   ("buffer full" only when no campaign has work)
  autoclip.loop.fetch_allowed(conn, cfg, campaign_id, now, head=...) (existing, only used through the loop)

Rules under test:
  1. A full clip buffer stops clipping only. Joined campaigns with no sources whose fetch is allowed are still
     fetched, one per heavy job, each in turn across consecutive heavy jobs, even when a higher ranked campaign
     has unclipped footage.
  2. The buffer is judged per account lane. A campaign "serves" an active account when that account could post
     its clips under the existing platform payout and niche rules. Clipping a campaign's footage is allowed when
     at least one active account it serves has fewer than cfg.clip_buffer ready clips eligible for that account.
  3. When the picker has candidates but picks nothing it logs a debug event containing "heavy picker" with a
     reason per campaign.

The live scenario: accounts ig_music (instagram, music), ig_gaming (instagram, gaming) and yt_gaming (youtube,
gaming); eight ready clips, all from music campaigns that pay instagram only; a joined gaming campaign paying
instagram and youtube with unclipped footage; four joined campaigns with no sources whose fail:fetch counter is at
the limit with no recorded head, while the repo head is readable (so the code counts as new and a retry is allowed).

Seams (same as test_join_gate_nospeech.py and test_fetch_fixes.py): fetch.run and clip.run are stubs that record
the campaign ids and source hashes they are given; the repo head is answered by a fake selfupdate.default_git; the
loop's own picker, heavy_job and fetch_allowed run for real. Ready clips are real rows (nichekit.ready_clip) with a
file, layers and a target platform, so they are eligible exactly where the existing platform and niche rules say.

Not covered, because the spec leaves it open: the wording of the reasons in the "heavy picker" event and the names
of its fields (the tests only look for the campaign ids and the marker text), and which campaign of several equal
candidates is fetched first (the tests check coverage and "one per job", never the order).
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopkit import neutralize_stages, pick_campaign, utcnow  # utcnow also installs the fixed midday clock
from nichekit import BOTH, CAMPAIGNS, GAMING_NICHE, MUSIC_NICHE, campaign, ready_clip
from test_join_gate_nospeech import (  # noqa: F401  (loop and now are pytest fixtures)
    add_sources, install_clip, install_fetch, kv_set, loop, now, use_settings)

from autoclip import db

MUSIC = [("jamieson", 90.0), ("ella", 80.0), ("personal", 70.0)]  # three music campaigns, ranked above the rest
FOOTAGE_ID = "cr-g-footage"
STUCK = [f"cr-g-stuck{i}" for i in (1, 2, 3, 4)]


# ----------------------------------------------------------------------------------------------------------------
# the world
# ----------------------------------------------------------------------------------------------------------------
def fleet(**flags) -> list[dict]:
    created = iso((utcnow() - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [{"id": "ig_music", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
                {"id": "ig_gaming", "platform": "instagram", "niche": GAMING_NICHE, "created_at": created},
                {"id": "yt_gaming", "platform": "youtube", "niche": GAMING_NICHE, "created_at": created}]
    for a in accounts:
        a.update(flags.get(a["id"], {}))
    return accounts


@pytest.fixture
def build(make_env, monkeypatch, public):
    def _build(accounts=None, **settings):
        public.result = False
        e = make_env(accounts if accounts is not None else fleet())
        neutralize_stages(monkeypatch)
        use_settings(e, **{"top_n_campaigns": 10, "clip_buffer": 8, **settings})
        return e
    return _build


@pytest.fixture
def env(build):
    return build()


@pytest.fixture
def heads(monkeypatch):
    """The ops repo head as the code base's git runner reports it (readable, so a counter with no head is old code)."""
    from autoclip import selfupdate

    state = {"now": "aaaaaaa1" + "0" * 32}
    monkeypatch.setattr(selfupdate, "default_git", lambda args, cwd=None, *a, **k: (0, state["now"] + "\n", ""))
    return state


def put(env, c, score: float, status: str = "joined"):
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), c.id))
    env.conn.commit()
    return c


def gaming_campaign(env, cid: str, score: float, platforms=None, footage: bool = True):
    """A joined gaming campaign (the title and brief of a real one), with one unclipped source when `footage`."""
    title, kind, brief, _lane = CAMPAIGNS["play3"]
    platforms = list(platforms or BOTH)
    c = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=title, kind=kind,
                      brief_text=brief, platforms=platforms, cpm_by_platform={p: 3.0 for p in platforms},
                      required_tags=["#acme"], required_mentions=["@acmepod"], score=float(score))
    put(env, c, score)
    if footage:
        add_sources(env, cid, 1)
    return c


def music_campaigns(env, tmp_path, ready: int = 8, footage: bool = True) -> list[str]:
    """The music campaigns (instagram only). `ready` ready clips are spread over them; each keeps one unclipped source."""
    ids, counts = [], [ready // 3 + (1 if i < ready % 3 else 0) for i in range(3)]
    for (key, score), n in zip(MUSIC, counts):
        c = put(env, campaign(key, score, platforms=["instagram"]), score)
        for i in range(n):
            ready_clip(env, tmp_path, f"m{i}", c.id, "instagram", 80.0 - i)
        if footage:
            add_sources(env, c.id, 1)
        ids.append(c.id)
    return ids


def fill_gaming_lane(env, tmp_path, platform: str, n: int = 8) -> str:
    """n ready clips of a gaming campaign that pays `platform` only: eligible for that platform's gaming account only."""
    c = gaming_campaign(env, f"cr-g-fill-{platform}", 20.0, platforms=[platform], footage=False)
    for i in range(n):
        ready_clip(env, tmp_path, f"{platform}{i}", c.id, platform, 70.0 - i)
    return c.id


def stuck_campaigns(env, ids=STUCK, score: float = 50.0) -> list[str]:
    """Joined, no sources, fail:fetch at the limit, no recorded head and no recorded time (a counter from old code)."""
    for i, cid in enumerate(ids):
        gaming_campaign(env, cid, score - i, footage=False)
        kv_set(env, f"fail:fetch:{cid}", 3)
    return list(ids)


def block_fetch(env, cid: str, head: str, now) -> None:
    """Stuck for real: three failures just now, on the code that is still the current code."""
    kv_set(env, f"fail:fetch:{cid}", 3)
    kv_set(env, f"fail:fetch_at:{cid}", iso(now))
    kv_set(env, f"fail:fetch_head:{cid}", head)


def live_world(env, tmp_path, stuck: bool = True) -> None:
    music_campaigns(env, tmp_path, ready=8)
    gaming_campaign(env, FOOTAGE_ID, 60.0)
    if stuck:
        stuck_campaigns(env)


def all_lanes_full(env, tmp_path) -> None:
    music_campaigns(env, tmp_path, ready=8)
    fill_gaming_lane(env, tmp_path, "instagram")
    fill_gaming_lane(env, tmp_path, "youtube")
    gaming_campaign(env, FOOTAGE_ID, 60.0)


def camp(env, cid: str):
    c = db.get_campaign(env.conn, cid)
    assert c is not None, cid
    return c


def run_jobs(env, loop, n: int) -> list[str]:
    return [loop.heavy_job(env.cfg) for _ in range(n)]


MUSIC_SHAS = {"cr-in-jamieson-src0", "cr-in-ella-src0", "cr-in-personal-src0"}


# ================================================================================================================
# 2. the per account lane buffer: loop.clip_allowed
# ================================================================================================================
def test_a_music_campaign_whose_only_served_lane_is_full_may_not_be_clipped(env, tmp_path):
    live_world(env, tmp_path, stuck=False)
    for cid in ("cr-in-jamieson", "cr-in-ella", "cr-in-personal"):
        assert loop_clip_allowed(env, cid) is False, f"{cid}: ig_music holds 8 ready clips it can post"


def test_a_gaming_campaign_may_be_clipped_although_eight_clips_are_ready_somewhere_else(env, tmp_path):
    live_world(env, tmp_path, stuck=False)
    assert loop_clip_allowed(env, FOOTAGE_ID) is True, "ig_gaming and yt_gaming have no ready clips"


def loop_clip_allowed(env, cid: str, now=None) -> bool:
    from autoclip import loop as loopmod

    return loopmod.clip_allowed(env.conn, env.cfg, camp(env, cid), now) if now is not None \
        else loopmod.clip_allowed(env.conn, env.cfg, camp(env, cid))


@pytest.mark.parametrize("ready,expected", [(0, True), (7, True), (8, False), (9, False), (12, False)])
def test_the_lane_is_full_at_exactly_clip_buffer_ready_clips(env, tmp_path, ready, expected):
    music_campaigns(env, tmp_path, ready=ready)
    assert loop_clip_allowed(env, "cr-in-jamieson") is expected, f"{ready} ready clips for ig_music, buffer 8"


@pytest.mark.parametrize("ready,expected", [(2, True), (3, False)])
def test_the_threshold_is_the_clip_buffer_setting(build, tmp_path, ready, expected):
    env = build(clip_buffer=3)
    music_campaigns(env, tmp_path, ready=ready)
    assert loop_clip_allowed(env, "cr-in-jamieson") is expected


def test_only_ready_clips_count_toward_the_lane(env, tmp_path):
    music_campaigns(env, tmp_path, ready=8)
    assert loop_clip_allowed(env, "cr-in-jamieson") is False
    first = env.rows("SELECT id FROM clips WHERE status='ready' ORDER BY id")[0][0]
    env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (first,))
    env.conn.commit()
    assert loop_clip_allowed(env, "cr-in-jamieson") is True, "an excluded clip is not a ready clip: 7 left"


def test_ready_clips_an_account_could_not_post_do_not_fill_its_lane(env, tmp_path):
    # eight ready gaming clips that pay instagram only fill ig_gaming, but yt_gaming cannot post them
    fill_gaming_lane(env, tmp_path, "instagram")
    gaming_campaign(env, "cr-g-yt", 60.0, platforms=["youtube"])
    assert loop_clip_allowed(env, "cr-g-yt") is True, "a youtube only campaign serves yt_gaming, which is empty"


def test_a_campaign_is_refused_when_the_only_account_it_serves_is_full(env, tmp_path):
    fill_gaming_lane(env, tmp_path, "instagram")
    gaming_campaign(env, "cr-g-ig", 60.0, platforms=["instagram"])
    assert loop_clip_allowed(env, "cr-g-ig") is False, "an instagram only gaming campaign serves ig_gaming alone"


def test_a_campaign_serving_two_accounts_is_allowed_while_either_has_room(env, tmp_path):
    fill_gaming_lane(env, tmp_path, "instagram")
    gaming_campaign(env, FOOTAGE_ID, 60.0)
    assert loop_clip_allowed(env, FOOTAGE_ID) is True, "ig_gaming is full but yt_gaming is empty"
    fill_gaming_lane(env, tmp_path, "youtube")
    assert loop_clip_allowed(env, FOOTAGE_ID) is False, "both lanes it serves are full now"


def test_a_lane_that_is_full_only_for_the_other_niche_does_not_count(env, tmp_path):
    music_campaigns(env, tmp_path, ready=8)
    gaming_campaign(env, FOOTAGE_ID, 60.0, platforms=["instagram"])
    assert loop_clip_allowed(env, FOOTAGE_ID) is True, "ig_gaming has none; the eight music clips are ig_music's"


def test_a_campaign_that_serves_no_active_account_is_never_clipped(build, tmp_path):
    env = build(fleet(ig_gaming={"active": False}))
    gaming_campaign(env, "cr-g-ig", 60.0, platforms=["instagram"])
    assert loop_clip_allowed(env, "cr-g-ig") is False, "its only account is inactive and no other account can post it"


def test_an_inactive_account_does_not_make_room(build, tmp_path):
    env = build(fleet(ig_gaming={"active": False}))
    fill_gaming_lane(env, tmp_path, "youtube")
    gaming_campaign(env, FOOTAGE_ID, 60.0)
    assert loop_clip_allowed(env, FOOTAGE_ID) is False, "ig_gaming is empty but inactive; yt_gaming, the active one, is full"


def test_a_campaign_whose_platform_has_no_account_in_its_niche_is_never_clipped(env, tmp_path):
    title, kind, brief, _lane = CAMPAIGNS["jamieson"]
    c = make_campaign(id="cr-m-yt", url="https://www.contentrewards.example/c/cr-m-yt", title=title, kind=kind,
                      brief_text=brief, platforms=["youtube"], cpm_by_platform={"youtube": 3.0}, score=85.0)
    put(env, c, 85.0)
    add_sources(env, c.id, 1)
    assert loop_clip_allowed(env, "cr-m-yt") is False, "there is no active youtube account for music"


# ================================================================================================================
# 2 and 1. the heavy job on the live scenario
# ================================================================================================================
def test_the_picker_chooses_the_gaming_footage_although_eight_clips_are_ready(env, loop, tmp_path, now):
    live_world(env, tmp_path, stuck=False)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip", job
    source, c = job[1]
    assert c.id == FOOTAGE_ID and source.sha256 == f"{FOOTAGE_ID}-src0", (c.id, source.sha256)


def test_heavy_job_clips_the_gaming_footage_not_the_music_footage(env, loop, tmp_path, monkeypatch):
    live_world(env, tmp_path, stuck=False)
    clips = install_clip(monkeypatch, default="ok")
    out = loop.heavy_job(env.cfg)
    assert out.startswith("clipped"), f"eight ready clips in ig_music must not stop the gaming lanes: {out!r}"
    assert clips["shas"] == [f"{FOOTAGE_ID}-src0"]


def test_the_music_campaigns_remaining_footage_is_never_clipped_while_its_lane_is_full(env, loop, tmp_path, monkeypatch):
    live_world(env, tmp_path, stuck=False)
    clips = install_clip(monkeypatch, default="ok")
    run_jobs(env, loop, 4)
    assert clips["shas"] == [f"{FOOTAGE_ID}-src0"], clips["shas"]
    assert not set(clips["shas"]) & MUSIC_SHAS


def test_the_four_stuck_campaigns_are_each_fetched_in_the_live_scenario(env, loop, heads, tmp_path, monkeypatch):
    live_world(env, tmp_path)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    for _ in range(9):
        before = len(fetches["ids"])
        out = loop.heavy_job(env.cfg)
        assert len(fetches["ids"]) - before <= 1, f"one fetch per heavy job: {out!r}"
    assert sorted(fetches["ids"]) == sorted(STUCK), f"each stuck campaign fetched exactly once: {fetches['ids']}"
    assert f"{FOOTAGE_ID}-src0" in clips["shas"], "the gaming footage was clipped as well"
    assert not set(clips["shas"]) & MUSIC_SHAS, "the music footage stays unclipped while ig_music is full"


# ================================================================================================================
# 1. a full buffer never stops fetching
# ================================================================================================================
def test_with_every_lane_full_the_fetch_allowed_campaigns_are_fetched_one_per_job_then_buffer_full(
        env, loop, heads, tmp_path, monkeypatch):
    all_lanes_full(env, tmp_path)
    stuck_campaigns(env)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    order = []
    for n in range(1, 5):
        outs = loop.heavy_job(env.cfg)
        assert outs.startswith("fetched"), f"job {n}: a full buffer must not stop a fetch: {outs!r}"
        assert len(fetches["ids"]) == n, f"job {n}: exactly one fetch per heavy job, got {fetches['ids']}"
        order.append(fetches["ids"][-1])
    assert sorted(order) == sorted(STUCK) and len(set(order)) == 4, f"each campaign in turn: {order}"
    assert loop.heavy_job(env.cfg) == "buffer full", "nothing left to fetch and every lane is full"
    assert clips["shas"] == [], "no lane has room, so nothing is clipped"


def test_a_higher_ranked_campaign_with_unclipped_footage_does_not_hold_back_a_fetch(env, loop, heads, tmp_path, monkeypatch):
    music_campaigns(env, tmp_path, ready=8)  # ranks 90, 80, 70 with unclipped footage, lane full
    stuck_campaigns(env, ids=STUCK[:1], score=30.0)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    out = loop.heavy_job(env.cfg)
    assert out.startswith("fetched"), out
    assert fetches["ids"] == [STUCK[0]]
    assert clips["shas"] == []


def test_a_plain_campaign_without_sources_is_fetched_while_the_buffer_is_full(env, loop, tmp_path, monkeypatch):
    music_campaigns(env, tmp_path, ready=8, footage=False)
    gaming_campaign(env, "cr-g-new", 60.0, footage=False)  # no failure so far, fetch is allowed
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    out = loop.heavy_job(env.cfg)
    assert out.startswith("fetched") and fetches["ids"] == ["cr-g-new"], (out, fetches)


def test_a_campaign_whose_fetch_is_not_allowed_is_not_fetched_and_the_result_is_buffer_full(env, loop, heads, tmp_path,
                                                                                            now, monkeypatch):
    all_lanes_full(env, tmp_path)
    ids = stuck_campaigns(env, ids=STUCK[:2])
    for cid in ids:
        block_fetch(env, cid, heads["now"], now)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    assert run_jobs(env, loop, 3) == ["buffer full"] * 3
    assert fetches["ids"] == [] and clips["shas"] == []


def test_buffer_full_is_reported_only_when_no_campaign_has_work(env, loop, heads, tmp_path, monkeypatch):
    # eight ready clips exist (the old global rule would say "buffer full"), yet gaming has footage and room
    live_world(env, tmp_path, stuck=False)
    install_clip(monkeypatch, default="ok")
    assert loop.heavy_job(env.cfg) != "buffer full"


# ================================================================================================================
# 3. the picker says why it picked nothing
# ================================================================================================================
def picker_events(env) -> list[dict]:
    out = []
    logs = env.cfg.logs_dir
    for p in sorted(logs.glob("*.jsonl")) if logs.exists() else []:
        for line in p.read_text(encoding="utf-8").splitlines():
            if "heavy picker" in line.lower():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def work_order_skip_events(env) -> list[dict]:
    out = []
    logs = env.cfg.logs_dir
    for p in sorted(logs.glob("*.jsonl")) if logs.exists() else []:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("msg") == "work order skip":
                out.append(rec)
    return out


def test_a_debug_event_names_every_candidate_campaign_when_the_picker_picks_nothing(env, loop, heads, tmp_path, now,
                                                                                    monkeypatch):
    all_lanes_full(env, tmp_path)
    stuck = stuck_campaigns(env, ids=STUCK[:2])
    for cid in stuck:
        block_fetch(env, cid, heads["now"], now)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    install_clip(monkeypatch, default="ok")
    assert loop.heavy_job(env.cfg) == "buffer full"
    events = picker_events(env)
    assert events, "no event containing 'heavy picker' was logged although candidates existed and none was picked"
    assert all(e.get("level") == "debug" for e in events), [e.get("level") for e in events]
    text = json.dumps(events, default=str)
    candidates = ["cr-in-jamieson", "cr-in-ella", "cr-in-personal", FOOTAGE_ID]
    missing = [cid for cid in candidates if cid not in text]
    assert not missing, f"no reason was logged for: {missing}"
    skips = {e.get("campaign_id"): e for e in work_order_skip_events(env)}
    for cid in stuck:
        assert cid in skips, f"fetch-exhausted {cid} must be reported in 'work order skip', got {skips}"
        assert skips[cid].get("level") == "debug" and skips[cid].get("why") == "fetch_exhausted", skips[cid]
