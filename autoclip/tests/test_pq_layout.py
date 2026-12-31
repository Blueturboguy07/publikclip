"""Post quality loop, layout rules (docs/POST_QUALITY.md, section "Layout": PQ12 recorded layout, PQ13 layout wish).

Written from the rule text only. Expected values come from `rule_layout` below (the PQ12 mapping as written) and
from the PQ13 formula. PQ13 does not fix the number s, so the tests use what the rules do say about it: every value
keeps a share of min(0.10, 1/(2n)) = 0.10 (PQ6), so with two values s is in [0.1, 0.9], and one s must explain the
wish at every job count.
"""
from __future__ import annotations

import json
import math
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

import pqkit as K
from conftest import make_campaign
from pqkit import NOW, add_post, pq, reading, rec, world

SEED = 20261230
GOLD = 0.6180339887498949
VALUES = ("split_screen", "blurred_background", "full_frame")


def prop(n):
    def wrap(fn):
        return seed(SEED)(settings(max_examples=n, deadline=None, database=None,
                                   suppress_health_check=list(HealthCheck))(fn))
    return wrap


def rule_layout(entry):
    """PQ12, in the order the rule gives."""
    if entry.get("finished_edit") is True:
        return None
    if entry.get("layout") not in ("full", "tall", "bands"):
        return None
    share = entry.get("whole_share")
    if isinstance(share, (int, float)) and not isinstance(share, bool) and 0.5 < share <= 1:
        return "blurred_background"
    return "full_frame"


@pytest.fixture
def env(make_env):
    e = make_env(K.ACCOUNTS)
    K.campaign(e.conn)
    return e


# ---- PQ12 the mapping ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("entry, want", [
    ({"layout": "tall"}, "full_frame"),
    ({"layout": "bands"}, "full_frame"),
    ({"layout": "tall", "whole_share": 0.51}, "blurred_background"),
    ({"layout": "bands", "whole_share": 1}, "blurred_background"),
    ({"layout": "tall", "whole_share": 0.5}, "full_frame"),
    ({"layout": "bands", "whole_share": 1.01}, "full_frame"),
    ({"layout": "bands", "whole_share": "0.9"}, "full_frame"),
    ({"layout": "split_screen", "whole_share": 0.9}, None),
    ({"whole_share": 0.9}, None),
    ({"layout": "full"}, "full_frame"),
    ({"layout": "full", "whole_share": 0.5}, "full_frame"),
    ({"layout": "full", "whole_share": 0.51}, "blurred_background"),
    ({"layout": "full", "whole_share": 1}, "blurred_background"),
    ({"layout": "full", "whole_share": 1.01}, "full_frame"),
    ({"layout": "full", "whole_share": "0.9"}, "full_frame"),
    ({"layout": "full", "whole_share": None}, "full_frame"),
    ({"layout": "full", "whole_share": "1"}, "full_frame"),
    ({"layout": "full", "whole_share": True}, "full_frame"),
    ({"layout": "full", "whole_share": math.nan}, "full_frame"),
    ({"layout": "full", "whole_share": math.inf}, "full_frame"),
    ({"layout": "full", "whole_share": -math.inf}, "full_frame"),
    ({"layout": "bands", "finished_edit": True}, None),
    ({"layout": "full", "finished_edit": False}, "full_frame"),
    ({"layout": "split_screen"}, None),
    ({"layout": "portrait"}, None),
    ({}, None),
])
def test_PQ12_the_engines_entry_is_mapped(entry, want):
    assert pq().recorded_layout(entry) == want


entries = st.fixed_dictionaries({}, optional={
    "layout": st.sampled_from(["full", "tall", "bands", "split_screen", "", "other", None]),
    "whole_share": st.one_of(st.none(), st.floats(-1, 2), st.sampled_from([0, 0.5, 1, "0.8", "1", True, False, math.nan, math.inf, -math.inf])),
    "finished_edit": st.sampled_from([True, False, None]),
    "score": st.integers(0, 100),
})


@prop(400)
@given(entry=entries)
def test_PQ12_property_the_mapping_follows_the_rule_and_never_says_split_screen(entry):
    got = pq().recorded_layout(dict(entry))
    assert got == rule_layout(entry)
    assert got != "split_screen"


# ---- PQ12 earlier clips --------------------------------------------------------------------------------------
def old_clip(env_cfg, conn, folder, *, stored="", beside=None, post_evidence=None, account="yt1",
             platform="youtube", age_h=240.0, now=NOW):
    """A posted clip from before the layout was recorded. Returns (clip id, post id, video path)."""
    pid = add_post(conn, account=account, platform=platform, age_h=age_h, now=now)
    cid = conn.execute("SELECT clip_id FROM posts WHERE id=?", (pid,)).fetchone()[0]
    video = folder / f"{cid}.mp4"
    video.write_bytes(b"not really a video")
    meta = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
    meta["path"] = str(video)
    if stored:
        meta["layout"] = stored
    conn.execute("UPDATE clips SET path=?, json=? WHERE id=?", (str(video), json.dumps(meta), cid))
    conn.commit()
    if beside is not None:
        video.with_suffix(".evidence.json").write_text(beside if isinstance(beside, str) else json.dumps(beside))
    if post_evidence is not None:
        env_cfg.evidence_dir.mkdir(parents=True, exist_ok=True)
        (env_cfg.evidence_dir / f"{pid}.json").write_text(json.dumps(post_evidence))
    return cid, pid, video


def stored_layout(conn, cid):
    from autoclip import db

    return db.get_clip(conn, cid).layout or ""


def test_PQ12_backfill_fills_only_what_the_evidence_settles(env, tmp_path):
    def old(**kw):
        return old_clip(env.cfg, env.conn, tmp_path, **kw)[0]

    beside = old(beside={"layout": "bands", "whole_share": 0.9})
    of_post = old(post_evidence={"layout": "full"})
    nothing = old()
    has_one = old(stored="full_frame", beside={"layout": "bands", "whole_share": 0.9})
    finished = old(beside={"layout": "full", "finished_edit": True})
    broken = old(beside="{not json")
    both = old(beside={"layout": "full"}, post_evidence={"layout": "tall", "whole_share": 0.9})
    before = json.loads(env.conn.execute("SELECT json FROM clips WHERE id=?", (beside,)).fetchone()[0])

    assert pq().backfill_layouts(env.conn, env.cfg) == 3
    assert stored_layout(env.conn, beside) == "blurred_background"
    assert stored_layout(env.conn, of_post) == "full_frame"
    assert stored_layout(env.conn, both) == "full_frame", "the file beside the video comes first"
    assert stored_layout(env.conn, has_one) == "full_frame", "a layout already there is never changed"
    for cid in (nothing, finished, broken):
        assert stored_layout(env.conn, cid) == ""
    after = json.loads(env.conn.execute("SELECT json FROM clips WHERE id=?", (beside,)).fetchone()[0])
    after.pop("layout")
    before.pop("layout", None)
    assert {k: after[k] for k in before} == before, "nothing else about the clip changes"
    assert pq().backfill_layouts(env.conn, env.cfg) == 0


settling = st.sampled_from([{"layout": "full"}, {"layout": "tall", "whole_share": 0.9}, {"layout": "full", "whole_share": 0.9}])
unsettling = st.sampled_from([{}, {"layout": "other"}, {"layout": "bands", "finished_edit": True}])


@st.composite
def old_rows(draw):
    stored = draw(st.sampled_from(["", "", "", "full_frame", "split_screen", "blurred_background", "made_up"]))
    beside = draw(st.one_of(st.none(), settling, unsettling, st.just("{broken")))
    post = draw(st.one_of(st.none(), settling, unsettling))
    return stored, beside, post


@prop(40)
@given(rows_=st.lists(old_rows(), max_size=5))
def test_PQ12_property_backfill_counts_what_it_fills_and_changes_nothing_else(rows_):
    with world() as w:
        K.campaign(w.conn)
        made = [(old_clip(w.cfg, w.conn, w.home, stored=s, beside=b, post_evidence=p)[0], s, b, p)
                for s, b, p in rows_]
        want = {cid: s or (rule_layout(b) if isinstance(b, dict) else None) or rule_layout(p or {}) or "" for cid, s, b, p in made}
        filled = sum(1 for cid, s, _b, _p in made if not s and want[cid])
        assert pq().backfill_layouts(w.conn, w.cfg) == filled
        assert {cid: stored_layout(w.conn, cid) for cid in want} == want
        assert pq().backfill_layouts(w.conn, w.cfg) == 0


def test_PQ12_every_enabled_pass_fills_before_it_reads(env, tmp_path):
    cid, pid, _video = old_clip(env.cfg, env.conn, tmp_path, beside={"layout": "tall", "whole_share": 0.9}, age_h=60)
    seen = []

    def studio(account_id, post_url):
        seen.append(stored_layout(env.conn, cid))
        return reading(stayed=70, viewed=90)

    pq().run(env.conn, env.cfg, NOW, reader=studio)
    assert seen == ["blurred_background"]
    late = old_clip(env.cfg, env.conn, tmp_path, beside={"layout": "full"}, age_h=10)[0]  # nothing to read
    pq().run(env.conn, env.cfg, NOW, reader=studio)
    assert stored_layout(env.conn, late) == "full_frame"


def set_quality(e, on):
    f = e.home / "accounts.yaml"
    data = json.loads(f.read_text())
    data["settings"] = {**(data.get("settings") or {}), "quality": {"enabled": on}}
    f.write_text(json.dumps(data))
    e.cfg.settings = {**(e.cfg.settings or {}), "quality": {"enabled": on}}


def test_PQ12_turned_off_a_pass_fills_nothing(env, tmp_path):
    cid = old_clip(env.cfg, env.conn, tmp_path, beside={"layout": "tall", "whole_share": 0.9})[0]
    set_quality(env, False)
    pq().run(env.conn, env.cfg, NOW, reader=lambda *a: reading(stayed=70, viewed=90))
    assert stored_layout(env.conn, cid) == ""


@pytest.mark.parametrize("stored, beside, want", [
    ("", {"layout": "bands", "whole_share": 0.9}, "blurred_background"),
    ("", {"layout": "full"}, "full_frame"),
    ("", None, None),
    ("split_screen", {"layout": "bands", "whole_share": 0.9}, "split_screen"),
    ("full_frame", {"layout": "bands", "whole_share": 0.9}, "full_frame"),
    ("made_up", {"layout": "bands", "whole_share": 0.9}, None),
])
def test_PQ12_traits_uses_the_clips_layout_and_else_its_evidence(env, tmp_path, stored, beside, want):
    from autoclip import db

    cid = old_clip(env.cfg, env.conn, tmp_path, stored=stored, beside=beside)[0]
    assert pq().traits(db.get_clip(env.conn, cid))["layout"] == want


# ---- PQ12 new clips, through the real clip step --------------------------------------------------------------
NEW_ENTRIES = [{"layout": "tall", "whole_share": 0.9}, {"layout": "bands", "whole_share": 0.9}, {"layout": "full"}, {"layout": "full", "whole_share": 0.8},
               {"layout": "bands", "finished_edit": True}, {}]


def test_PQ12_a_new_clip_records_the_layout_the_engine_named(make_env, monkeypatch, public, tmp_path):
    import autoclip.clip as clip
    from autoclip import db
    from autoclip.types import Source
    from test_source_verdicts import FakePublikclip

    class LayoutFake(FakePublikclip):
        def _script(self, sha, how):
            lines, code = super()._script(sha, "ok")
            render = self.jobs / sha / "render.json"
            data = json.loads(render.read_text())
            first = data["outputs"][0]
            outputs = []
            for i, extra in enumerate(NEW_ENTRIES):
                mp4 = self.jobs / sha / f"clip{i}.mp4"
                mp4.write_bytes(f"video {i}".encode())
                outputs.append({**first, "clip": i, "path": str(mp4), "score": 80.0 - i, "phash": f"ph-{i}",
                                "segments": [{"start": 100.0 * i, "end": 100.0 * i + 32.0}], **extra})
            render.write_text(json.dumps({"outputs": outputs}))
            (self.jobs / sha / "score.json").write_text(json.dumps({"clips": [
                {"summary": f"He quit a six figure job for idea number {i}"} for i in range(len(outputs))]}))
            return lines, code

    public.result = False
    e = make_env([{"id": "ig0", "platform": "instagram", "niche": "podcasts",
                   "created_at": "2026-06-01T00:00:00+00:00"}])
    wt = tmp_path / "publikclip-worktree"
    (wt / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(wt))
    monkeypatch.setattr(subprocess, "Popen", LayoutFake(tmp_path, None, "ok"))
    c = make_campaign(id="cr-new", source="contentrewards", url="https://www.contentrewards.example/c/cr-new")
    e.seed.campaign(c)
    e.conn.execute("UPDATE campaigns SET status='joined' WHERE id=?", (c.id,))
    e.conn.commit()

    made = clip.run(e.conn, e.cfg, Source(campaign_id=c.id, path="/tmp/autoclip-newsha.mp4", sha256="newsha"),
                    db.get_campaign(e.conn, c.id))
    got = {r.clip_index: db.get_clip(e.conn, r.id).layout for r in made}
    assert got == {i: rule_layout(x) or "" for i, x in enumerate(NEW_ENTRIES)}


@pytest.mark.parametrize("beside", [None, "{not json", "", {}, {"layout": "other"},
                                    {"layout": "bands", "finished_edit": True}],
                         ids=["missing", "not-json", "empty", "no-keys", "unknown-layout", "finished-edit"])
def test_PQ12_the_posts_copy_is_asked_when_the_file_beside_the_video_gives_nothing(env, tmp_path, beside):
    cid = old_clip(env.cfg, env.conn, tmp_path, beside=beside, post_evidence={"layout": "tall", "whole_share": 0.9})[0]
    assert pq().backfill_layouts(env.conn, env.cfg) == 1
    assert stored_layout(env.conn, cid) == "blurred_background"


# ---- PQ13 the wish -------------------------------------------------------------------------------------------
def shown_as(conn, layout, n, stayed, *, account="yt1", platform="youtube"):
    """`n` posted and read clips of one layout."""
    now = datetime.now(timezone.utc)
    for i in range(n):
        pid = add_post(conn, account=account, platform=platform, age_h=120 + i, now=now, views=1000)
        cid = conn.execute("SELECT clip_id FROM posts WHERE id=?", (pid,)).fetchone()[0]
        meta = json.loads(conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        meta["layout"] = layout
        conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(meta), cid))
        conn.commit()
        rec(conn, pid, now - timedelta(hours=1), stayed=stayed, viewed=stayed)


_JOB_CLIP = [0]


def job(conn, job_id, clips=1):
    """An earlier clipping job: its clips carry the job id."""
    from autoclip import db
    from autoclip.types import ClipRecord

    for _ in range(clips):
        _JOB_CLIP[0] += 1
        cid = f"job-clip-{_JOB_CLIP[0]}"
        db.save_clip(conn, ClipRecord(id=cid, campaign_id="cr-1", source_sha256=f"sha-{cid}",
                                      path=f"/tmp/{cid}.mp4", job_id=job_id))


def options(e, conn=None, **campaign):
    from autoclip import clip, learn

    conn = conn or e.conn
    res = learn.update(conn, e.cfg, datetime.now(timezone.utc))
    assert "error" not in res, res
    c = make_campaign(id="cr-next", platforms=["youtube"], cpm_by_platform={"youtube": 3.0}, **campaign)
    return clip.build_options(conn, e.cfg, c)


def wished(opts):
    assert opts.get("layout_wish") in (None, "blurred_background")
    return "layout_wish" in opts


def frac(n):
    return (n * GOLD) % 1.0


def wishes(e, upto, conn=None):
    """Whether the next job gets the wish when n = 0 .. upto-1 jobs have been made."""
    out = []
    for n in range(upto):
        out.append(wished(options(e, conn)))
        job(conn or e.conn, f"job-{n}")
    return out


def threshold(pattern):
    """The interval the one s must lie in, or a failure when no single s explains the pattern."""
    yes = [frac(n) for n, w in enumerate(pattern) if w]
    no = [frac(n) for n, w in enumerate(pattern) if not w]
    lo, hi = max(yes, default=0.0), min(no, default=1.0)
    assert lo < hi, f"no share s gives this: wished up to {lo}, not wished from {hi}"
    return lo, hi


def test_PQ13_eight_posts_of_each_layout_give_a_wish_that_follows_the_share(env):
    shown_as(env.conn, "blurred_background", 8, 70)
    shown_as(env.conn, "full_frame", 8, 14)
    pattern = wishes(env, 90)
    lo, hi = threshold(pattern)
    assert 0.5 < hi and lo <= 0.9 and hi >= 0.1, "the layout people stay for has the larger share, at most 0.9"
    assert pattern[0] and pattern[5] and not pattern[8]  # frac: 0, 0.090 (< 0.1), 0.944 (> 0.9)
    assert abs(sum(pattern) / len(pattern) - (lo + hi) / 2) < 0.05


def test_PQ13_when_the_full_picture_holds_better_the_wish_is_rare(env):
    shown_as(env.conn, "blurred_background", 8, 14)
    shown_as(env.conn, "full_frame", 8, 70)
    pattern = wishes(env, 90)
    lo, hi = threshold(pattern)
    assert lo < 0.5 and hi >= 0.1
    assert pattern[0] and pattern[5] and sum(pattern) < 45


TRIAL = [frac(n) < 0.2 for n in range(20)]  # s = 0.2 while fewer than 8 blurred posts have a q


@pytest.mark.parametrize("blurred, full", [(8, 7), (30, 0), (9, 1)])
def test_PQ13_enough_blurred_posts_and_too_few_full_ones_give_no_wish(env, blurred, full):
    shown_as(env.conn, "blurred_background", blurred, 70)
    shown_as(env.conn, "full_frame", full, 14)
    assert wishes(env, 9) == [False] * 9


@pytest.mark.parametrize("blurred, full", [(0, 0), (7, 8), (0, 30), (7, 7), (1, 0)])
def test_PQ13_under_eight_blurred_posts_one_job_in_five_tries_it(env, blurred, full):
    shown_as(env.conn, "blurred_background", blurred, 70)
    shown_as(env.conn, "full_frame", full, 14)
    assert wishes(env, 20) == TRIAL


def test_PQ13_split_screen_posts_are_not_evidence_for_the_wish(env):
    shown_as(env.conn, "split_screen", 12, 70)
    shown_as(env.conn, "blurred_background", 8, 56)
    shown_as(env.conn, "full_frame", 7, 14)
    assert wishes(env, 9) == [False] * 9  # 8 blurred, and split screen does not prove a second group


def test_PQ13_blurred_posts_that_have_no_quality_do_not_end_the_trial(env):
    now = datetime.now(timezone.utc)
    shown_as(env.conn, "blurred_background", 7, 70)
    for i in range(6):  # published, never read: no q
        pid = add_post(env.conn, age_h=100 + i, now=now)
        env.conn.execute("UPDATE clips SET json=json_set(json,'$.layout','blurred_background') "
                         "WHERE id=(SELECT clip_id FROM posts WHERE id=?)", (pid,))
    env.conn.commit()
    assert wishes(env, 12) == TRIAL[:12]


def test_PQ13_what_instagram_viewers_did_does_not_count_for_youtube(make_env):
    e = make_env(K.ACCOUNTS + [{"id": "ig1", "platform": "instagram", "niche": "podcasts",
                                "created_at": "2026-06-01T00:00:00+00:00", "active_hours": [14, 16]}])
    K.campaign(e.conn)
    shown_as(e.conn, "blurred_background", 8, 70, account="ig1", platform="instagram")
    shown_as(e.conn, "full_frame", 8, 14, account="ig1", platform="instagram")
    assert wishes(e, 12) == TRIAL[:12]


def test_PQ13_a_trial_wish_alone_keeps_the_mixes_learned_earlier(env):
    mix = ["bold_claim"] * 8 + ["curiosity_gap"] * 2 + ["visual_shock"] * 2
    env.conn.execute("INSERT INTO learn_policy(key,value,updated_at) VALUES('hook_archetypes',?,?)",
                     (json.dumps(mix), NOW.isoformat()))
    env.conn.commit()
    from autoclip import clip

    got, took_over = pq().option_mix(env.conn, env.cfg, "youtube", NOW)
    assert (got, took_over) == ({"layout_wish": "blurred_background"}, False)
    opts = clip.build_options(env.conn, env.cfg,
                              make_campaign(id="cr-next", platforms=["youtube"], cpm_by_platform={"youtube": 3.0}))
    assert opts.get("layout_wish") == "blurred_background"
    assert opts.get("hook_archetypes") == mix


@pytest.mark.parametrize("campaign", [
    {"brief_text": "Full-screen vertical video only."},
    {"kind": "music"},
])
def test_PQ13_the_campaign_wins_over_the_trial_wish_too(env, campaign):
    assert wished(options(env))
    assert not wished(options(env, **campaign))


def test_PQ13_turned_off_there_is_no_trial_wish(env):
    set_quality(env, False)
    assert not wished(options(env))


def test_PQ13_a_job_with_many_clips_counts_once_and_a_clip_with_no_job_not_at_all(env):
    shown_as(env.conn, "blurred_background", 8, 70)
    shown_as(env.conn, "full_frame", 8, 14)
    for n in range(8):
        job(env.conn, f"job-{n}")
    assert not wished(options(env))  # 8 jobs: frac 0.944
    job(env.conn, "job-3", clips=5)  # still 8 jobs
    job(env.conn, None, clips=4)
    job(env.conn, "", clips=4)
    assert not wished(options(env))


@pytest.mark.parametrize("campaign", [
    {"brief_text": "Full-screen vertical video only."},
    {"brief_text": "No blurred bars or blur fill at the top or bottom."},
    {"kind": "music"},
])
def test_PQ13_a_campaign_that_wants_the_full_picture_or_music_gets_no_wish(env, campaign):
    shown_as(env.conn, "blurred_background", 8, 70)
    shown_as(env.conn, "full_frame", 8, 14)
    assert wished(options(env)), "setup: an ordinary campaign gets the wish at this job count"
    assert not wished(options(env, **campaign))


def test_PQ13_turned_off_there_is_no_wish(env):
    shown_as(env.conn, "blurred_background", 8, 70)
    shown_as(env.conn, "full_frame", 8, 14)
    assert wished(options(env))
    set_quality(env, False)
    assert not wished(options(env))


@prop(6)
@given(good=st.integers(0, 100), bad=st.integers(0, 100), n_blurred=st.integers(8, 14), n_full=st.integers(8, 14),
       per_job=st.lists(st.integers(1, 3), min_size=60, max_size=60))
def test_PQ13_property_over_many_jobs_the_share_with_the_wish_comes_close_to_one_share(good, bad, n_blurred, n_full,
                                                                                      per_job):
    with world() as w:
        K.campaign(w.conn)
        shown_as(w.conn, "blurred_background", n_blurred, good)
        shown_as(w.conn, "full_frame", n_full, bad)
        pattern = []
        for n, clips in enumerate(per_job):
            pattern.append(wished(options(w)))
            job(w.conn, f"job-{n}", clips)
            job(w.conn, None)
        lo, hi = threshold(pattern)
        assert hi >= 0.1 and lo <= 0.9
        assert pattern[0] and pattern[5] and not pattern[8]
        assert abs(sum(pattern) / len(pattern) - (lo + hi) / 2) < 0.07


@prop(12)
@given(blurred=st.integers(0, 10), full=st.integers(0, 10), stayed=st.tuples(st.integers(0, 100), st.integers(0, 100)),
       n=st.integers(0, 14))
def test_PQ13_property_without_both_groups_the_wish_is_the_trial_or_nothing(blurred, full, stayed, n):
    if blurred >= 8 and full >= 8:
        full = 7
    with world() as w:
        K.campaign(w.conn)
        shown_as(w.conn, "blurred_background", blurred, stayed[0])
        shown_as(w.conn, "full_frame", full, stayed[1])
        for i in range(n):
            job(w.conn, f"job-{i}")
        assert wished(options(w)) is (blurred < 8 and frac(n) < 0.2)
