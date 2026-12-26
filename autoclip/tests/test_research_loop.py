"""Research inside the loop, fetch and clip (RESEARCH.md 6.11, 7.1 to 7.3; AC-11, AC-16, AC-24, E18, E22).

The loop is driven through loop.tick and loop.pick_heavy_job with the stages that are not under test neutralized (loopkit).
Fetch runs against a fake downloader and the fake yt-dlp; clip runs against a fake pipeline process.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from loopkit import neutralize_stages
from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (NOW, TOUR_URL, FakeExtractor, add_case_channel, add_tour_world, hours, insert_suggestion, install_ytdlp,
                         iso, watch_url)

BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500}
ACCOUNTS = [{"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(NOW - timedelta(days=12))}]
MOMENTS = [{"start_s": 715, "end_s": 797, "weight": 1.0, "origin": "heatmap", "note": "replay peak"}]


def status_of(env, rid):
    return env.rows("SELECT status FROM research_suggestions WHERE id=?", (rid,))[0]["status"]


# ---------------------------------------------------------------------------------------------------------------
# 6.11 and AC-16: loop.tick
# ---------------------------------------------------------------------------------------------------------------
class ResearchSpy:
    def __init__(self, *, error: str | None = None, gate: threading.Event | None = None) -> None:
        self.calls = 0
        self.error = error
        self.gate = gate
        self.started = threading.Event()

    def __call__(self, conn, cfg, *a, **k):
        self.calls += 1
        self.started.set()
        if self.gate is not None:
            self.gate.wait(timeout=20)
        if self.error:
            raise RuntimeError(self.error)
        return SimpleNamespace(status="ok")


@pytest.fixture
def tickenv(renv_factory, monkeypatch):
    """A loop environment: one account, scout every 6 hours, research every 30 minutes, nothing else to do."""
    neutralize_stages(monkeypatch)
    env = renv_factory(research={"every_h": 0.5}, settings={"scout_every_h": 6}, accounts=ACCOUNTS)
    from autoclip import loop

    st = loop.State()
    yield env, st
    st.research_pool.shutdown(wait=True)
    st.pool.shutdown(wait=True)


def install_spy(monkeypatch, **kw) -> ResearchSpy:
    from autoclip import research

    spy = ResearchSpy(**kw)
    monkeypatch.setattr(research, "run", spy)
    return spy


def set_kv(env, **pairs):
    from autoclip import db

    for k, v in pairs.items():
        db.kv_set(env.conn, k.replace("__", ":"), iso(v))
    env.conn.commit()


def test_research_starts_on_its_own_worker_after_a_scout_and_is_collected_by_the_next_tick(tickenv, monkeypatch):
    from autoclip import db, loop

    env, st = tickenv
    spy = install_spy(monkeypatch)
    set_kv(env, last__scout=NOW - hours(7))        # the scout is due: this very tick runs it, then research follows
    out = loop.tick(env.conn, env.cfg, st, now=NOW)
    assert out.get("research") == "started"
    assert st.research_future.result(timeout=20) == "ok"
    assert spy.calls == 1
    assert db.kv_time(env.conn, "last:research") is not None
    out2 = loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=1))
    assert out2.get("research") == "ok", "the finished run is collected and its status reported"
    assert spy.calls == 1, "not due again yet"
    out3 = loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=2))
    assert "research" not in out3, "the key appears only when a run started or was collected"


def test_research_waits_for_a_scout_that_finished_after_the_last_research(tickenv, monkeypatch):
    from autoclip import loop

    env, st = tickenv
    spy = install_spy(monkeypatch)
    set_kv(env, last__research=NOW - hours(1), last__scout=NOW - hours(2))    # research is due, but no newer scout
    out = loop.tick(env.conn, env.cfg, st, now=NOW)
    assert "research" not in out and spy.calls == 0
    set_kv(env, last__scout=NOW - timedelta(minutes=30))
    out = loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=1))
    assert out.get("research") == "started"
    assert st.research_future.result(timeout=20) == "ok"


def test_research_is_not_started_when_it_is_disabled(renv_factory, monkeypatch):
    from autoclip import loop

    neutralize_stages(monkeypatch)
    env = renv_factory(research={"enabled": False, "every_h": 0.5}, settings={"scout_every_h": 6}, accounts=ACCOUNTS)
    spy = install_spy(monkeypatch)
    st = loop.State()
    try:
        set_kv(env, last__scout=NOW - hours(7))
        out = loop.tick(env.conn, env.cfg, st, now=NOW)
        assert "research" not in out and spy.calls == 0
    finally:
        st.research_pool.shutdown(wait=True)
        st.pool.shutdown(wait=True)


def test_research_never_holds_up_the_heavy_pool_or_the_tick(tickenv, monkeypatch):
    from autoclip import loop

    env, st = tickenv
    gate = threading.Event()
    spy = install_spy(monkeypatch, gate=gate)
    try:
        set_kv(env, last__scout=NOW - hours(7))
        out = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
        assert spy.started.wait(timeout=20), "research began"
        assert out.get("research") == "started"
        assert "heavy" in out and "post" in out and "submit" in out, "everything else in the tick still ran while research was busy"
        assert not st.research_future.done()
        again = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW + timedelta(minutes=45))
        assert spy.calls == 1, "a second research run is not started while one is running"
        assert "heavy" in again
    finally:
        gate.set()
    assert st.research_future.result(timeout=20) == "ok"


def test_ac16_a_research_function_that_raises_is_logged_and_the_tick_goes_on(tickenv, monkeypatch):
    from autoclip import db, loop

    env, st = tickenv
    install_spy(monkeypatch, error="planted failure inside research")
    set_kv(env, last__scout=NOW - hours(7))
    out = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
    assert out.get("research") == "started"
    assert "heavy" in out and "post" in out and "submit" in out, "posts, submits and the heavy pool were not stopped"
    assert st.research_future.result(timeout=20) == "error"
    assert "planted failure inside research" in loop.STAGE_ERRORS.get("research", "")
    out2 = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW + timedelta(minutes=1))
    assert out2.get("research") == "error" and "post" in out2 and "heavy" in out2
    logged = env.logs_text()
    assert "planted failure inside research" in logged
    last = db.kv_time(env.conn, "last:research")
    assert last is not None and last <= NOW - hours(0.5) + timedelta(minutes=31), "a failed run is retried after the short delay"


def test_ac16_a_failed_research_run_is_retried_after_the_normal_failure_delay_not_at_once(tickenv, monkeypatch):
    from autoclip import loop

    env, st = tickenv
    spy = install_spy(monkeypatch, error="planted failure inside research")
    set_kv(env, last__scout=NOW - hours(7))
    loop.tick(env.conn, env.cfg, st, now=NOW)
    st.research_future.result(timeout=20)
    loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=10))        # collects the failure
    assert spy.calls == 1
    set_kv(env, last__scout=NOW + timedelta(minutes=5))
    loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=12))
    assert spy.calls == 1, "still inside the retry delay"
    out = loop.tick(env.conn, env.cfg, st, now=NOW + timedelta(minutes=45))
    assert out.get("research") == "started" and st.research_future.result(timeout=20) == "error"
    assert spy.calls == 2


def test_ac16_a_research_stage_that_cannot_be_imported_does_not_break_the_tick(tickenv, monkeypatch):
    from autoclip import loop, research

    env, st = tickenv
    monkeypatch.delattr(research, "run")
    set_kv(env, last__scout=NOW - hours(7))
    out = loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=NOW)
    assert "post" in out and "heavy" in out
    st.research_future and st.research_future.result(timeout=20)


# ---------------------------------------------------------------------------------------------------------------
# 7.2: which source the loop clips first
# ---------------------------------------------------------------------------------------------------------------
def joined_world(renv_factory, n_sources=4, campaigns=1):
    from autoclip import db, loop
    from autoclip.types import Source

    env = renv_factory(research=dict(BIG), accounts=ACCOUNTS)
    shas, urls = {}, {}
    for c in range(campaigns):
        cid = f"cr-{c + 1}"
        env.add_campaign(cid, title="Clip the Tour Podcast", urls=["https://www.youtube.com/@TheTourPodcast"],
                         score=80.0 - 10 * c, status="joined")
        for i in range(n_sources):
            sha = hashlib.sha256(f"{cid}-{i}".encode()).hexdigest()
            db.save_source(env.conn, Source(campaign_id=cid, path=f"/tmp/autoclip-{cid}-{i}.mp4", sha256=sha))
            shas[(cid, i)] = sha
            urls[(cid, i)] = watch_url(f"src{c}{i}aaaaaaa"[:11])
    ids = [c.id for _l, _r, c in loop.report_order(env.conn, env.cfg, NOW)[0]]
    assert ids == [f"cr-{c + 1}" for c in range(campaigns)], "precondition: the picker lists these campaigns"
    return env, shas, urls


def origin(env, sha, cid, url, suggestion=None):
    env.conn.execute("INSERT INTO source_origin(sha256,campaign_id,video_url,suggestion_id,created_at) VALUES (?,?,?,?,?)",
                     (sha, cid, url, suggestion, iso(NOW)))
    env.conn.commit()


def pick(env):
    from autoclip import loop

    job = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    if job is None:
        return None
    kind, payload = job
    return (kind, payload[0].sha256) if kind == "clip" else (kind, payload.id)


def mark_clipped(env, sha):
    from autoclip import db

    db.kv_set(env.conn, f"clipped:{sha}", 1)


def test_ac7_2_queued_first_then_suggestion_score_then_sources_research_knows_nothing_about(renv_factory):
    env, shas, urls = joined_world(renv_factory)
    low = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", 0)], score=20.0, status="new")
    high = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", 1)], score=50.0, status="new")
    queued = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", 2)], score=10.0, status="queued")
    for i, sid_ in ((0, low), (1, high), (2, queued)):
        origin(env, shas[("cr-1", i)], "cr-1", urls[("cr-1", i)], sid_)
    order = []
    for _ in range(4):
        job = pick(env)
        assert job is not None and job[0] == "clip"
        order.append(job[1])
        mark_clipped(env, job[1])
    assert order == [shas[("cr-1", 2)], shas[("cr-1", 1)], shas[("cr-1", 0)], shas[("cr-1", 3)]]
    assert pick(env) is None


def test_7_2_without_any_suggestion_the_order_is_exactly_todays(renv_factory):
    env, shas, urls = joined_world(renv_factory, n_sources=3)
    todays_first = env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-1'")[0]["sha256"]
    assert pick(env) == ("clip", todays_first)


def test_7_2_equal_priorities_keep_todays_order(renv_factory):
    env, shas, urls = joined_world(renv_factory, n_sources=3)
    rows = env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-1'")
    for i in range(3):
        sid_ = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", i)], score=30.0, status="new")
        origin(env, shas[("cr-1", i)], "cr-1", urls[("cr-1", i)], sid_)
    assert pick(env) == ("clip", rows[0]["sha256"])


def test_7_2_research_never_changes_the_campaign_order(renv_factory):
    env, shas, urls = joined_world(renv_factory, n_sources=1, campaigns=2)
    sid_ = insert_suggestion(env.conn, "cr-2", "source", urls[("cr-2", 0)], score=300.0, status="queued")
    origin(env, shas[("cr-2", 0)], "cr-2", urls[("cr-2", 0)], sid_)
    assert pick(env) == ("clip", shas[("cr-1", 0)]), "the better campaign is still served first"
    mark_clipped(env, shas[("cr-1", 0)])
    assert pick(env) == ("clip", shas[("cr-2", 0)])


def test_7_2_a_source_that_failed_three_times_is_skipped_however_good_research_thinks_it_is(renv_factory):
    from autoclip import db

    env, shas, urls = joined_world(renv_factory, n_sources=2)
    sid_ = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", 0)], score=90.0, status="queued")
    origin(env, shas[("cr-1", 0)], "cr-1", urls[("cr-1", 0)], sid_)
    db.kv_set(env.conn, f"fail:clip:{shas[('cr-1', 0)]}", 3)
    assert pick(env) == ("clip", shas[("cr-1", 1)])


def test_7_2_an_already_clipped_source_is_not_picked_again_whatever_its_score(renv_factory):
    env, shas, urls = joined_world(renv_factory, n_sources=2)
    sid_ = insert_suggestion(env.conn, "cr-1", "source", urls[("cr-1", 1)], score=90.0, status="queued")
    origin(env, shas[("cr-1", 1)], "cr-1", urls[("cr-1", 1)], sid_)
    mark_clipped(env, shas[("cr-1", 1)])
    assert pick(env) == ("clip", shas[("cr-1", 0)])


# ---------------------------------------------------------------------------------------------------------------
# 7.1 and AC-11 / E22: fetch
# ---------------------------------------------------------------------------------------------------------------
class Downloader:
    """A fake `downloader(url, dest_dir) -> [paths]`: writes one small distinct file per URL."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, url, dest_dir, *a, **k):
        self.urls.append(url)
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(url.encode()).hexdigest()[:12] + ".mp4"
        p = dest_dir / name
        p.write_bytes(f"pretend media for {url}".encode())
        return [p]


def fetch_world(renv_factory, monkeypatch, footage):
    """The tour channel in the fake yt-dlp (the default extractor of fetch's allowed-source re-check) and a joined campaign."""
    env = renv_factory(research=dict(BIG))
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    install_ytdlp(monkeypatch, fx)
    env.add_campaign("cr-1", urls=list(footage), score=80.0, status="joined")
    return env, fx


def origin_rows(env):
    return {r["video_url"]: r for r in env.rows("SELECT * FROM source_origin")}


def test_fetch_downloads_the_researched_videos_instead_of_the_newest_three(renv_factory, monkeypatch):
    from autoclip import fetch, research

    env, fx = fetch_world(renv_factory, monkeypatch, [TOUR_URL])
    env.run(fx)
    rows = env.suggestions("cr-1", kind="source", statuses=("new",))
    assert len(rows) >= 2, "precondition: research found fast videos on the channel"
    queued_url = sorted(rows)[-1]
    research.queue(env.conn, env.cfg, rows[queued_url].id, mode="app", now=NOW)
    wanted = research.preferred_urls(env.conn, "cr-1", limit=fetch.MAX_ITEMS_PER_URL)
    assert wanted[0] == queued_url and set(wanted) <= set(rows)
    dl = Downloader()
    got = fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    assert dl.urls == wanted, "exactly the researched videos, best first, and not the channel link"
    assert TOUR_URL not in dl.urls
    assert len(got) == len(wanted)
    origins = origin_rows(env)
    for url in wanted:
        o = origins[url]
        assert o["campaign_id"] == "cr-1" and o["suggestion_id"] == rows[url].id
    assert {o["sha256"] for o in origins.values()} == {s.sha256 for s in got}


def test_fetch_without_preferred_urls_downloads_the_link_exactly_as_before(renv_factory, monkeypatch):
    from autoclip import fetch

    env, fx = fetch_world(renv_factory, monkeypatch, [TOUR_URL])
    dl = Downloader()
    got = fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    assert dl.urls == [TOUR_URL] and len(got) == 1


def test_fetch_never_downloads_from_a_brief_derived_row(renv_factory, monkeypatch):
    from autoclip import fetch

    env, fx = fetch_world(renv_factory, monkeypatch, [TOUR_URL])
    insert_suggestion(env.conn, "cr-1", "source", watch_url("briefonly01"), score=90.0, status="queued", requires_join=True,
                      metrics={"origin_entry": TOUR_URL})
    dl = Downloader()
    fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    assert dl.urls == [TOUR_URL]


def test_fetch_checks_that_a_researched_video_still_belongs_to_the_allowed_link(renv_factory, monkeypatch):
    """A row that points at a video of another channel (a stale or tampered row) is not downloaded for this campaign."""
    from autoclip import fetch

    env, fx = fetch_world(renv_factory, monkeypatch, [TOUR_URL])
    hub_video = "Ai8SGntEqO7"      # a Reaction Hub video of the fixtures, not allowed for this campaign
    insert_suggestion(env.conn, "cr-1", "source", watch_url(hub_video), score=99.0, status="queued",
                      metrics={"origin_entry": TOUR_URL})
    dl = Downloader()
    fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    assert watch_url(hub_video) not in dl.urls


def test_fetch_of_a_single_video_link_downloads_that_video_and_records_its_origin(renv_factory, monkeypatch):
    from autoclip import fetch

    url = watch_url("8pvJG72rFp_")
    env, fx = fetch_world(renv_factory, monkeypatch, [url])
    sid_ = insert_suggestion(env.conn, "cr-1", "source", url, score=40.0, status="new")
    dl = Downloader()
    got = fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    assert dl.urls == [url] and len(got) == 1
    o = origin_rows(env)[url]
    assert o["sha256"] == got[0].sha256 and o["suggestion_id"] == sid_


def test_ac11_e22_fetch_given_a_reference_url_downloads_nothing_and_says_why(renv_factory, monkeypatch):
    from autoclip import fetch

    ref_url = watch_url("refrefref01")
    plain = "https://cdn.example.com/media/episode-212.mp4"
    env, fx = fetch_world(renv_factory, monkeypatch, [ref_url, "https://youtu.be/refrefref01?t=5", plain])
    ref_id = insert_suggestion(env.conn, "cr-1", "reference", ref_url, score=40.0, status="new")
    dl = Downloader()
    try:
        fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
        raised = False
    except Exception as e:  # noqa: BLE001
        assert type(e).__name__ == "ReferenceReupload"
        raised = True
    assert not any("refrefref01" in u for u in dl.urls), "a proof clip is never downloaded, in any spelling"
    if not raised:
        assert plain in dl.urls, "the rest of the campaign's footage is still fetched"
        assert "ReferenceReupload" in env.logs_text(), "the skip is logged"
    for r in origin_rows(env).values():
        assert r["suggestion_id"] != ref_id and "refrefref01" not in r["video_url"]
    assert env.rows("SELECT COUNT(*) AS n FROM source_origin WHERE suggestion_id=?", (ref_id,))[0]["n"] == 0


def test_ac11_fetch_with_a_reference_url_leaves_nothing_on_disk(renv_factory, monkeypatch):
    from autoclip import fetch

    ref_url = watch_url("refrefref02")
    env, fx = fetch_world(renv_factory, monkeypatch, [ref_url])
    insert_suggestion(env.conn, "cr-1", "reference", ref_url, status="new")
    dl = Downloader()
    try:
        got = fetch.run(env.conn, env.cfg, "cr-1", downloader=dl)
    except Exception:  # noqa: BLE001
        got = []
    assert got == [] and dl.urls == []
    sources_dir = env.cfg.sources_dir / "cr-1"
    assert not sources_dir.exists() or not any(sources_dir.iterdir())
    assert env.rows("SELECT COUNT(*) AS n FROM sources")[0]["n"] == 0


# ---------------------------------------------------------------------------------------------------------------
# 7.3 and AC-24: clip options and "used"
# ---------------------------------------------------------------------------------------------------------------
class FakePipeline:
    """Stands in for the publikclip process: records the options file it was given and writes a render and score stage."""

    def __init__(self, env, fail: bool = False) -> None:
        self.env = env
        self.fail = fail
        self.options: list[dict] = []

    def __call__(self, cfg, source, options_file):
        self.options.append(json.loads(Path(options_file).read_text(encoding="utf-8")))
        if self.fail:
            raise RuntimeError("publikclip failed: planted pipeline failure")
        job = Path(cfg.home) / "fake_job"
        job.mkdir(parents=True, exist_ok=True)
        mp4 = job / "clip0.mp4"
        mp4.write_bytes(b"not really a video")
        (job / "render.json").write_text(json.dumps({"outputs": [{
            "clip": 0, "path": str(mp4), "duration": 32.0, "score": 81.0, "best_platform": "instagram",
            "originality": ["context_card"], "caption_preset": "bold", "card_style": "a", "phash": "ph-research-1",
            "segments": [{"start": 715.0, "end": 747.0}]}]}))
        (job / "score.json").write_text(json.dumps({"clips": [{"summary": "He quit a six figure job for this one idea"}]}))
        return job, {"ok": True}


def clip_world(renv_factory, monkeypatch, *, fail=False):
    from autoclip import clip, db
    from autoclip.types import Source

    env = renv_factory(research=dict(BIG), accounts=ACCOUNTS)
    camp = env.add_campaign("cr-1", title="Clip the Tour Podcast", urls=[TOUR_URL], score=80.0, status="joined")
    sha = hashlib.sha256(b"episode 212").hexdigest()
    src = Source(campaign_id="cr-1", path="/tmp/autoclip-episode-212.mp4", sha256=sha)
    db.save_source(env.conn, src)
    url = watch_url("8pvJG72rFp_")
    rid = insert_suggestion(env.conn, "cr-1", "source", url, score=41.88, status="queued", moments=MOMENTS)
    insert_suggestion(env.conn, "cr-1", "reference", watch_url("refrefref01"), score=30.0, status="new",
                      title="A 2,000 follower account got 60,000 views on this", related=url,
                      moments=[{"start_s": 300, "end_s": 330, "weight": 0.5, "origin": "reference", "note": ""}])
    origin(env, sha, "cr-1", url, rid)
    pipe = FakePipeline(env, fail=fail)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)
    return env, camp, src, rid, pipe


def test_ac24_the_pipeline_gets_the_moment_hints_and_reference_hooks_for_the_source(renv_factory, monkeypatch):
    from autoclip import clip

    env, camp, src, rid, pipe = clip_world(renv_factory, monkeypatch)
    ready = clip.run(env.conn, env.cfg, src, camp)
    assert len(ready) == 1 and len(pipe.options) == 1
    opts = pipe.options[0]
    hints = sorted((h["start_s"], h["end_s"], h["weight"]) for h in opts["moment_hints"])
    assert hints == [(300, 330, 0.5), (715, 797, 1.0)], "the source moments plus those of the reference that points at it"
    assert all(set(h) == {"start_s", "end_s", "weight"} for h in opts["moment_hints"])
    assert opts["reference_hooks"] == ["A 2,000 follower account got 60,000 views on this"]
    assert opts["title"] == "Clip the Tour Podcast", "the existing options are all still there"


def test_ac24_after_the_clip_stage_the_suggestion_is_used(renv_factory, monkeypatch):
    from autoclip import clip

    env, camp, src, rid, _pipe = clip_world(renv_factory, monkeypatch)
    assert status_of(env, rid) == "queued"
    clip.run(env.conn, env.cfg, src, camp)
    assert status_of(env, rid) == "used"


def test_e18_a_used_suggestion_is_never_offered_as_new_again(renv_factory, monkeypatch):
    from autoclip import clip, research

    env, camp, src, rid, _pipe = clip_world(renv_factory, monkeypatch)
    clip.run(env.conn, env.cfg, src, camp)
    assert rid not in {s.id for s in research.list_suggestions(env.conn, campaign_id="cr-1")}
    assert research.preferred_urls(env.conn, "cr-1", limit=5) == []


def test_ac24_a_clip_stage_that_fails_leaves_the_suggestion_queued(renv_factory, monkeypatch):
    from autoclip import clip

    env, camp, src, rid, pipe = clip_world(renv_factory, monkeypatch, fail=True)
    with pytest.raises(RuntimeError):
        clip.run(env.conn, env.cfg, src, camp)
    assert len(pipe.options) == 1 and status_of(env, rid) == "queued"


def test_a_source_research_never_saw_gets_no_hints_but_the_campaigns_reference_hooks(renv_factory, monkeypatch):
    from autoclip import clip, db
    from autoclip.types import Source

    env, camp, _src, rid, pipe = clip_world(renv_factory, monkeypatch)
    other = Source(campaign_id="cr-1", path="/tmp/autoclip-owner-upload.mp4", sha256=hashlib.sha256(b"owner upload").hexdigest())
    db.save_source(env.conn, other)
    clip.run(env.conn, env.cfg, other, camp)
    opts = pipe.options[0]
    assert opts["moment_hints"] == []
    assert opts["reference_hooks"] == ["A 2,000 follower account got 60,000 views on this"]
    assert status_of(env, rid) == "queued", "an unrelated source does not use up the suggestion"


def test_a_campaign_with_no_research_rows_still_gets_both_keys_as_empty_lists(renv_factory, monkeypatch):
    from autoclip import clip, db
    from autoclip.types import Source

    env, camp, _src, rid, pipe = clip_world(renv_factory, monkeypatch)
    env.conn.execute("DELETE FROM research_suggestions")
    env.conn.commit()
    other = Source(campaign_id="cr-1", path="/tmp/autoclip-plain.mp4", sha256=hashlib.sha256(b"plain").hexdigest())
    db.save_source(env.conn, other)
    clip.run(env.conn, env.cfg, other, camp)
    assert pipe.options[0]["moment_hints"] == [] and pipe.options[0]["reference_hooks"] == []
