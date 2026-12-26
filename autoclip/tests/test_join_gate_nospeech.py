"""Join gate and no-speech handling in the heavy lane (spec only).

Scenario: a fresh account, several open campaigns ranked by score, joins that succeed but give footage
that cannot be used (no sources, or sources with no speech). The loop must not burn the whole queue of
campaigns on dead joins:

  1. join budget: settings.max_joins_per_day (default 10); kv `joins:<YYYY-MM-DD>` counts only status "joined";
  2. one pending join at a time (loop.pending_joined);
  3. clip.NoSpeech marks the source (kv nospeech:<sha256>), is not a clip failure, never mutes the render
     lane, and tells the owner once when every source of a campaign has no speech;
  4. unrelated behavior is unchanged.

Seams (same style as test_selfheal_loop.py): contentrewards.join_campaign, fetch.run and clip.run are replaced
by stubs; the loop's own pick_heavy_job, join_stage, heavy_job and pending_joined run for real.
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import make_campaign
from loopkit import loop_accounts, neutralize_stages, utcnow  # utcnow also installs the fixed midday clock

MAX_FAILS = 3
SPEECHLESS = "no speech found in the source video"


# ----------------------------------------------------------------------------------------------------------
# fixtures and helpers
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


def use_settings(env, **settings) -> None:
    """Rewrite accounts.yaml with a `settings:` block and reload the config (the real way a setting is set)."""
    from autoclip import config

    path = env.home / "accounts.yaml"
    data = json.loads(path.read_text())
    assert "accounts" in data, "make_env layout changed"
    data["settings"] = dict(settings)
    path.write_text(json.dumps(data, indent=2))
    env.cfg = config.load()


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10)
    return e


def add_campaign(env, cid, score, status="open", source="contentrewards"):
    c = make_campaign(id=cid, source=source, url=f"https://www.contentrewards.example/c/{cid}")
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=?, score=? WHERE id=?", (status, score, cid))
    env.conn.commit()
    return c


def add_joined(env, cid, score=50.0):
    return add_campaign(env, cid, score, status="joined")


def add_sources(env, cid, n=1):
    shas = []
    for i in range(n):
        sha = f"{cid}-src{i}"
        env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                         (sha, cid, f"/tmp/autoclip-{sha}.mp4", "2026-12-01T00:00:00+00:00"))
        shas.append(sha)
    env.conn.commit()
    return shas


def kv(env, key):
    from autoclip import db

    return db.kv_get(env.conn, key)


def kv_set(env, key, value):
    from autoclip import db

    db.kv_set(env.conn, key, value)


def day_dates(env, now):
    """The calendar dates that may name today's budget key: UTC and the pacing zone."""
    from autoclip.post import pacing

    tz = pacing.zone(env.cfg)
    return {now.astimezone(timezone_utc()).date().isoformat(), now.astimezone(tz).date().isoformat()}


def timezone_utc():
    from datetime import timezone

    return timezone.utc


def seed_joins(env, now, n):
    for d in day_dates(env, now):
        kv_set(env, f"joins:{d}", n)


def joins_total(env, now):
    """Joins counted today, whichever zone named the key. Never more than one key is written for a day."""
    rows = env.rows("SELECT key, value FROM kv WHERE key LIKE 'joins:%'")
    assert len(rows) <= 1, f"one budget key per day expected, got {rows}"
    return int(rows[0][1]) if rows else 0


def job_cid(job):
    payload = job[1]
    items = payload if isinstance(payload, (tuple, list)) else [payload]
    for it in items:
        if isinstance(it, str):
            return it
        if hasattr(it, "campaign_id"):
            return it.campaign_id
        if hasattr(it, "id"):
            return it.id
    return None


def install_join(monkeypatch, statuses=None, default="joined"):
    import autoclip.submit.contentrewards as cr

    state = {"urls": [], "ids": []}

    def join_campaign(*a, **k):
        url = next(x for x in [*a, *k.values()] if isinstance(x, str) and x.startswith("http"))
        cid = str(url).rsplit("/", 1)[-1]
        state["urls"].append(url)
        state["ids"].append(cid)
        return SimpleNamespace(status=(statuses or {}).get(cid, default), footage_urls=[], detail="stub")

    monkeypatch.setattr(cr, "join_campaign", join_campaign)
    return state


def install_fetch(monkeypatch, env, tmp_path, per_campaign=2, fail=False):
    """fetch.run records sources for the campaign (the footage a join made available), or raises."""
    import autoclip.fetch as fetchmod
    from autoclip.types import Source

    state = {"ids": []}

    def run(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        state["ids"].append(cid)
        if fail:
            raise RuntimeError("download failed: footage link is not reachable")
        out = []
        for sha in add_sources(env, cid, per_campaign):
            p = tmp_path / f"{sha}.mp4"
            p.write_bytes(b"\x00" * 64)
            out.append(Source(campaign_id=cid, path=str(p), sha256=sha))
        return out

    monkeypatch.setattr(fetchmod, "run", run)
    return state


def install_clip(monkeypatch, behaviours=None, default="nospeech"):
    """clip.run by source sha: 'nospeech' raises clip.NoSpeech, 'crash' raises a plain RuntimeError,
    'ok' returns no clips."""
    import autoclip.clip as clipmod

    state = {"shas": []}

    def run(conn, cfg, source, campaign):
        state["shas"].append(source.sha256)
        how = (behaviours or {}).get(source.sha256, default)
        if how == "nospeech":
            raise clipmod.NoSpeech(SPEECHLESS)
        if how == "crash":
            raise RuntimeError("publikclip failed (exit 1): render crashed")
        return []

    monkeypatch.setattr(clipmod, "run", run)
    return state


def drive(env, loop, now, max_steps=60):
    """Run heavy jobs the way the worker does until the picker has nothing; return the (kind, campaign) steps."""
    steps = []
    for _ in range(max_steps):
        job = loop.pick_heavy_job(env.conn, env.cfg, now)
        if job is None:
            break
        steps.append((job[0], job_cid(job)))
        loop.heavy_job(env.cfg)
    return steps


def speech_notes(env):
    """How many times the owner was told about footage without speech: the larger of the notify_owner log
    events and the needs-you lines that mention it."""
    logged = 0
    for p in sorted(env.cfg.logs_dir.glob("*.jsonl")) if env.cfg.logs_dir.exists() else []:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("notify_owner") and "no speech" in str(rec.get("msg", "")).lower():
                logged += 1
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [ln for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
             if "no speech" in ln.lower()]
    return max(logged, len(lines))


# ----------------------------------------------------------------------------------------------------------
# 1. join budget
# ----------------------------------------------------------------------------------------------------------
def test_a_joined_result_counts_one_join_today(env, loop, monkeypatch, now):
    add_campaign(env, "cr-a", 90)
    install_join(monkeypatch)
    loop.join_stage(env.conn, env.cfg, "cr-a")
    assert joins_total(env, now) == 1
    key = env.rows("SELECT key FROM kv WHERE key LIKE 'joins:%'")[0][0]
    assert key.split(":", 1)[1] in day_dates(env, now)


def test_two_joined_results_count_two(env, loop, monkeypatch, now):
    add_campaign(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    install_join(monkeypatch)
    loop.join_stage(env.conn, env.cfg, "cr-a")
    loop.join_stage(env.conn, env.cfg, "cr-b")
    assert joins_total(env, now) == 2


@pytest.mark.parametrize("status", ["already_joined", "failed_safe", "blocked", "needs_owner"])
def test_only_a_fresh_join_spends_budget(env, loop, monkeypatch, now, status):
    add_campaign(env, "cr-a", 90)
    install_join(monkeypatch, {"cr-a": status})
    loop.join_stage(env.conn, env.cfg, "cr-a")
    assert joins_total(env, now) == 0, f"status {status} must not use the daily join budget"


def test_picker_stops_joining_once_the_default_cap_of_ten_is_reached(env, loop, now):
    add_campaign(env, "cr-b", 80)
    seed_joins(env, now, 10)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join"


def test_picker_still_joins_below_the_cap(env, loop, now):
    add_campaign(env, "cr-b", 80)
    seed_joins(env, now, 2)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-b"


def test_cap_reached_still_fetches_for_a_joined_campaign_without_sources(env, loop, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    seed_joins(env, now, 10)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-a"


def test_cap_reached_still_clips_a_source_of_a_joined_campaign(env, loop, now):
    add_joined(env, "cr-a", 90)
    add_sources(env, "cr-a", 1)
    add_campaign(env, "cr-b", 80)
    seed_joins(env, now, 10)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip"


def test_a_raised_cap_of_five_allows_the_fourth_and_fifth_join(env, loop, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=5)
    add_campaign(env, "cr-b", 80)
    for used in (3, 4):
        seed_joins(env, now, used)
        job = loop.pick_heavy_job(env.conn, env.cfg, now)
        assert job is not None and job[0] == "join", f"join number {used + 1} must be allowed with a cap of 5"
    seed_joins(env, now, 5)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join"


def test_a_lowered_cap_of_one_blocks_the_second_join(env, loop, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=1)
    add_campaign(env, "cr-b", 80)
    seed_joins(env, now, 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join"


def test_yesterdays_joins_do_not_use_todays_budget(env, loop, now):
    add_campaign(env, "cr-b", 80)
    yesterday = (now - timedelta(days=1)).date().isoformat()
    kv_set(env, f"joins:{yesterday}", 3)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join"


def test_the_budget_day_follows_the_pacing_time_zone(env, loop, monkeypatch, now):
    """12:00 UTC is already the next calendar day in Auckland (UTC+13 in December)."""
    use_settings(env, top_n_campaigns=10, timezone="Pacific/Auckland")
    add_campaign(env, "cr-a", 90)
    install_join(monkeypatch)
    local_day = (now + timedelta(hours=13)).date().isoformat()
    utc_day = now.date().isoformat()
    assert local_day != utc_day
    loop.join_stage(env.conn, env.cfg, "cr-a")
    keys = [r[0] for r in env.rows("SELECT key FROM kv WHERE key LIKE 'joins:%'")]
    assert keys == [f"joins:{local_day}"], keys
    add_campaign(env, "cr-b", 80)
    (sha,) = add_sources(env, "cr-a", 1)
    kv_set(env, f"clipped:{sha}", 2)  # cr-a is productive, so only the budget decides
    kv_set(env, f"joins:{utc_day}", 3)  # the UTC day is over in that zone: this must not block
    kv_set(env, f"joins:{local_day}", 0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join"


# ----------------------------------------------------------------------------------------------------------
# 2. one pending join at a time
# ----------------------------------------------------------------------------------------------------------
def _pending_case(env, kind):
    """Set up campaign cr-a for one pending-state case; return whether it must be pending."""
    if kind == "no_sources":
        add_joined(env, "cr-a")
        return True
    if kind == "no_sources_fetch_exhausted":
        add_joined(env, "cr-a")
        kv_set(env, "fail:fetch:cr-a", MAX_FAILS)
        return False
    if kind == "no_sources_fetch_failed_twice":
        add_joined(env, "cr-a")
        kv_set(env, "fail:fetch:cr-a", MAX_FAILS - 1)
        return True
    if kind == "sources_untouched":
        add_joined(env, "cr-a")
        add_sources(env, "cr-a", 2)
        return True
    if kind == "one_clipped":
        add_joined(env, "cr-a")
        a, _b = add_sources(env, "cr-a", 2)
        kv_set(env, f"clipped:{a}", 4)
        return False
    if kind == "all_nospeech":
        add_joined(env, "cr-a")
        for sha in add_sources(env, "cr-a", 2):
            kv_set(env, f"nospeech:{sha}", "1")
        return False
    if kind == "all_clip_failed":
        add_joined(env, "cr-a")
        for sha in add_sources(env, "cr-a", 2):
            kv_set(env, f"fail:clip:{sha}", MAX_FAILS)
        return False
    if kind == "mixed_dead_and_one_open":
        add_joined(env, "cr-a")
        a, b, c = add_sources(env, "cr-a", 3)
        kv_set(env, f"nospeech:{a}", "1")
        kv_set(env, f"fail:clip:{b}", MAX_FAILS)
        return True
    if kind == "fetch_exhausted_but_has_sources":
        add_joined(env, "cr-a")
        add_sources(env, "cr-a", 1)
        kv_set(env, "fail:fetch:cr-a", MAX_FAILS)
        return True
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", [
    "no_sources", "no_sources_fetch_exhausted", "no_sources_fetch_failed_twice", "sources_untouched",
    "one_clipped", "all_nospeech", "all_clip_failed", "mixed_dead_and_one_open",
    "fetch_exhausted_but_has_sources"])
def test_pending_joined_follows_the_productive_and_exhausted_rules(env, loop, kind):
    expected = _pending_case(env, kind)
    assert set(loop.pending_joined(env.conn)) == ({"cr-a"} if expected else set())


def test_pending_joined_ignores_campaigns_that_are_not_joined_and_lists_only_the_pending(env, loop):
    add_campaign(env, "cr-open", 80, status="open")
    add_campaign(env, "cr-picked", 70, status="picked")
    add_joined(env, "cr-pending")
    add_joined(env, "cr-done")
    (sha,) = add_sources(env, "cr-done", 1)
    kv_set(env, f"clipped:{sha}", 3)
    assert set(loop.pending_joined(env.conn)) == {"cr-pending"}


def test_a_joined_campaign_without_sources_gets_fetched_and_blocks_the_next_join(env, loop, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    for _ in range(3):
        job = loop.pick_heavy_job(env.conn, env.cfg, now)
        assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-a"


def test_the_next_join_is_released_once_fetching_the_pending_campaign_is_exhausted(env, loop, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    kv_set(env, "fail:fetch:cr-a", MAX_FAILS - 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "fetch" and job_cid(job) == "cr-a"
    kv_set(env, "fail:fetch:cr-a", MAX_FAILS)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-b"


def test_unclipped_sources_of_a_pending_campaign_are_clipped_before_any_new_join(env, loop, now):
    add_joined(env, "cr-a", 90)
    add_sources(env, "cr-a", 2)
    add_campaign(env, "cr-b", 80)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip"


def test_a_productive_campaign_releases_the_next_join(env, loop, now):
    add_joined(env, "cr-a", 90)
    (sha,) = add_sources(env, "cr-a", 1)
    kv_set(env, f"clipped:{sha}", 3)
    add_campaign(env, "cr-b", 80)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-b"


def test_a_campaign_whose_clip_attempts_all_failed_releases_the_next_join(env, loop, now):
    add_joined(env, "cr-a", 90)
    for sha in add_sources(env, "cr-a", 2):
        kv_set(env, f"fail:clip:{sha}", MAX_FAILS)
    add_campaign(env, "cr-b", 80)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-b"


def test_one_pending_campaign_among_finished_ones_still_blocks_joining(env, loop, now):
    add_joined(env, "cr-done", 95)
    (sha,) = add_sources(env, "cr-done", 1)
    kv_set(env, f"clipped:{sha}", 2)
    add_joined(env, "cr-pending", 90)
    add_campaign(env, "cr-b", 80)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-pending"


# ----------------------------------------------------------------------------------------------------------
# 3. no speech
# ----------------------------------------------------------------------------------------------------------
def test_nospeech_is_a_runtime_error_subclass():
    clipmod = importlib.import_module("autoclip.clip")
    assert issubclass(clipmod.NoSpeech, RuntimeError)
    assert isinstance(clipmod.NoSpeech("x"), RuntimeError)


def test_a_nospeech_source_is_marked_and_not_counted_as_a_clip_failure(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    install_clip(monkeypatch, {sha: "nospeech"})
    loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{sha}") == "1"
    assert int(kv(env, f"fail:clip:{sha}") or 0) == 0


def test_a_nospeech_source_is_never_picked_again(env, loop, monkeypatch, now):
    add_joined(env, "cr-a")
    a, b = add_sources(env, "cr-a", 2)
    calls = install_clip(monkeypatch, {a: "nospeech", b: "nospeech"})
    for _ in range(6):
        loop.heavy_job(env.cfg)
    assert sorted(calls["shas"]) == sorted([a, b]), "each speechless source is tried exactly once"
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "clip"


def test_after_a_nospeech_source_the_other_sources_are_still_clipped(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    a, b, c = add_sources(env, "cr-a", 3)
    calls = install_clip(monkeypatch, {a: "nospeech", b: "nospeech", c: "ok"})
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert sorted(calls["shas"]) == sorted([a, b, c]), "a speechless source never stops its neighbours"


def test_four_nospeech_sources_do_not_mute_the_render_lane(env, loop, monkeypatch, now):
    from autoclip import selfheal

    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 4)
    add_joined(env, "cr-b", 40)
    shas += add_sources(env, "cr-b", 1)
    calls = install_clip(monkeypatch, default="nospeech")
    for _ in range(4):
        loop.heavy_job(env.cfg)
    assert len(set(calls["shas"])) >= 4, "four different sources went through the clip stage"
    assert all(kv(env, f"nospeech:{s}") == "1" for s in calls["shas"])
    assert selfheal.lane_muted(env.conn, "render", env.cfg) is None
    assert env.rows("SELECT COUNT(*) FROM fix_signatures WHERE lane='render' AND status IN "
                    "('muted')")[0][0] == 0
    # the lane still works: a source added later is still offered for clipping
    add_joined(env, "cr-c", 30)
    add_sources(env, "cr-c", 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip"


def test_a_plain_runtime_error_still_counts_as_a_clip_failure(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    install_clip(monkeypatch, {sha: "crash"})
    loop.heavy_job(env.cfg)
    assert int(kv(env, f"fail:clip:{sha}")) == 1
    assert kv(env, f"nospeech:{sha}") is None


def test_a_plain_runtime_error_three_times_exhausts_the_source_but_nospeech_is_not_set(env, loop, monkeypatch, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    calls = install_clip(monkeypatch, {sha: "crash"})
    for _ in range(MAX_FAILS + 2):
        loop.heavy_job(env.cfg)
    assert int(kv(env, f"fail:clip:{sha}")) == MAX_FAILS
    assert len(calls["shas"]) == MAX_FAILS
    assert kv(env, f"nospeech:{sha}") is None


def test_nospeech_and_crash_on_different_sources_are_booked_separately(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    quiet, broken = add_sources(env, "cr-a", 2)
    install_clip(monkeypatch, {quiet: "nospeech", broken: "crash"})
    for _ in range(2):
        loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{quiet}") == "1" and int(kv(env, f"fail:clip:{quiet}") or 0) == 0
    assert int(kv(env, f"fail:clip:{broken}")) == 1 and kv(env, f"nospeech:{broken}") is None


def test_owner_is_told_once_when_every_source_has_no_speech(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 3)
    install_clip(monkeypatch, default="nospeech")
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert speech_notes(env) == 1


def test_the_no_speech_alert_is_not_repeated_by_later_passes(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 2)
    install_clip(monkeypatch, default="nospeech")
    for _ in range(2):
        loop.heavy_job(env.cfg)
    assert speech_notes(env) == 1
    for _ in range(5):
        loop.heavy_job(env.cfg)
    assert speech_notes(env) == 1, "repeated passes must not tell the owner again"


def test_owner_is_not_told_while_a_source_still_has_speech(env, loop, monkeypatch):
    add_joined(env, "cr-a")
    quiet, loud = add_sources(env, "cr-a", 2)
    kv_set(env, f"clipped:{loud}", 3)  # this source already produced clips
    install_clip(monkeypatch, {quiet: "nospeech"})
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert kv(env, f"nospeech:{quiet}") == "1"
    assert speech_notes(env) == 0


# ----------------------------------------------------------------------------------------------------------
# whole scenario: fresh account, ranked open campaigns, joins that give unusable footage
# ----------------------------------------------------------------------------------------------------------
def ranked_campaigns(env, n=6):
    ids = [f"cr-{chr(ord('a') + i)}" for i in range(n)]
    for i, cid in enumerate(ids):
        add_campaign(env, cid, 90 - 10 * i)
    return ids


def test_speechless_footage_burns_at_most_three_joins_a_day(env, loop, monkeypatch, tmp_path, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=3)  # the default is 10 now; this scenario is about a cap of 3
    ids = ranked_campaigns(env)
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=2)
    install_clip(monkeypatch, default="nospeech")
    steps = drive(env, loop, now)
    assert joins["ids"] == ids[:3], f"top three campaigns by score are joined, in order; got {joins['ids']}"
    assert joins_total(env, now) == 3
    kinds = [k for k, _c in steps]
    assert kinds.count("join") == 3
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join"
    assert env.rows("SELECT status FROM campaigns WHERE id=?", (ids[3],))[0][0] == "open"


def test_each_join_is_worked_through_before_the_next_one(env, loop, monkeypatch, tmp_path, now):
    ids = ranked_campaigns(env)
    install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=2)
    install_clip(monkeypatch, default="nospeech")
    steps = drive(env, loop, now)
    first_b = steps.index(("join", ids[1]))
    assert ("fetch", ids[0]) in steps[:first_b]
    assert [c for k, c in steps[:first_b] if k == "clip"] and set(c for k, c in steps[:first_b] if k == "clip") == {ids[0]}


def test_a_cap_of_five_lets_the_scenario_join_five_campaigns(env, loop, monkeypatch, tmp_path, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=5)
    ids = ranked_campaigns(env, 7)
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    install_clip(monkeypatch, default="nospeech")
    drive(env, loop, now)
    assert joins["ids"] == ids[:5]
    assert joins_total(env, now) == 5


def test_a_dead_join_that_never_yields_footage_does_not_hold_the_queue_forever(env, loop, monkeypatch, tmp_path, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=3)  # the default is 10 now; this scenario is about a cap of 3
    ids = ranked_campaigns(env, 4)
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, fail=True)
    install_clip(monkeypatch, default="nospeech")
    drive(env, loop, now)
    assert joins["ids"] == ids[:3], "fetch failures exhaust a pending join, then the next campaign is joined"
    assert int(kv(env, f"fail:fetch:{ids[0]}")) >= MAX_FAILS


def test_a_productive_first_campaign_does_not_stop_the_queue_but_the_cap_still_applies(env, loop, monkeypatch, tmp_path, now):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=3)  # the default is 10 now; this scenario is about a cap of 3
    ids = ranked_campaigns(env, 5)
    add_joined_state = install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    install_clip(monkeypatch, {f"{ids[0]}-src0": "ok"}, default="nospeech")
    for _ in range(2):
        loop.heavy_job(env.cfg)  # join a, fetch a
    kv_set(env, f"clipped:{ids[0]}-src0", 2)  # its clip stage produced clips
    drive(env, loop, now)
    assert add_joined_state["ids"] == ids[:3]


# ----------------------------------------------------------------------------------------------------------
# 4. unrelated behavior unchanged
# ----------------------------------------------------------------------------------------------------------
def test_with_nothing_joined_the_top_ranked_open_campaign_is_joined(env, loop, now):
    add_campaign(env, "cr-low", 30)
    add_campaign(env, "cr-top", 95)
    add_campaign(env, "cr-mid", 60)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-top"
