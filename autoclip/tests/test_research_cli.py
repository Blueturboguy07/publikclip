"""The `autoclip research ...` and connection commands (RESEARCH.md 8.3, 9.1; AC-6, AC-15, AC-21, E30).

The commands run through cli.main with a temp AUTOCLIP_HOME. Network goes through the real yt-dlp wrapper of the module with
`yt_dlp.YoutubeDL` replaced by the fake world (researchkit.install_ytdlp), and the browser by a fake opener.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta

import pytest

from loopkit import _patch_everywhere
from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (LOGGED_IN, NOW, TOUR_URL, FakeExtractor, FakeOpener, add_case_channel, hours,
                         insert_suggestion, install_ytdlp, iso, no_dash, parse_ts, run_cli, single_json_line)

BIG = {"per_campaign_requests": 500, "max_requests_per_run": 500}
FAST = dict(age_h=48, views=3360)
MOMENTS = [{"start_s": 715, "end_s": 797, "weight": 1.0, "origin": "heatmap", "note": "replay peak"},
           {"start_s": 1795, "end_s": 1841, "weight": 0.6, "origin": "chapter", "note": ""}]
ITEM_KEYS = {"id", "campaign_id", "campaign_title", "marketplace", "kind", "url", "title", "channel", "thumbnail", "score", "reason",
             "moments", "metrics", "related_source_url", "status", "stale", "created_at", "updated_at"}
URL = "https://www.youtube.com/watch?v={}"


@pytest.fixture
def env(renv_factory):
    e = renv_factory(research=dict(BIG))
    e.add_campaign("cr-1", title="Clip the Tour Podcast", urls=[TOUR_URL], score=80.0)
    return e


def seed(env, n, status="new", cid="cr-1", kind="source", **kw):
    url = kw.pop("url", URL.format(f"cli{n:08d}"))
    return url, insert_suggestion(env.conn, cid, kind, url, status=status, **kw)


def ok_json(env, capsys, *argv, code=0):
    rc, out, _ = run_cli(env, capsys, *argv)
    payload = single_json_line(out)
    assert rc == code, f"exit {rc}, output {out[:300]}"
    no_dash(out)
    return payload


def fails(env, capsys, *argv, error):
    rc, out, _ = run_cli(env, capsys, *argv)
    payload = single_json_line(out)
    assert rc == 1, f"exit {rc}, output {out[:300]}"
    assert payload["ok"] is False and payload["error"] == error, payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    no_dash(out)
    return payload


def status_of(env, rid):
    return env.rows("SELECT status FROM research_suggestions WHERE id=?", (rid,))[0]["status"]


# ---------------------------------------------------------------------------------------------------------------
# AC-21: list --json
# ---------------------------------------------------------------------------------------------------------------
def test_ac21_list_json_on_an_empty_database_is_one_line_with_the_schema(env, capsys):
    p = ok_json(env, capsys, "research", "list", "--json")
    assert p["ok"] is True and p["schema"] == 1
    assert p["generated_at"].endswith("Z") and parse_ts(p["generated_at"])
    assert p["last_run"] is None and p["cooldowns"] == [] and p["suggestions"] == []


def test_ac21_list_json_items_carry_every_documented_field(env, capsys):
    url, rid = seed(env, 1, score=30.0, title="Episode 212, full interview", channel="The Tour Podcast", moments=MOMENTS,
                    reason="70 views an hour.", metrics={"views": 3360, "requires_join": False}, stale=1)
    p = ok_json(env, capsys, "research", "list", "--json")
    assert len(p["suggestions"]) == 1
    s = p["suggestions"][0]
    assert ITEM_KEYS <= set(s)
    assert (s["id"], s["campaign_id"], s["campaign_title"], s["marketplace"], s["kind"]) == (
        rid, "cr-1", "Clip the Tour Podcast", "contentrewards", "source")
    assert (s["url"], s["title"], s["channel"], s["score"], s["reason"], s["status"], s["stale"]) == (
        url, "Episode 212, full interview", "The Tour Podcast", 30.0, "70 views an hour.", "new", 1)
    assert s["moments"] == MOMENTS and s["metrics"]["views"] == 3360 and s["related_source_url"] is None
    assert parse_ts(s["created_at"]) and parse_ts(s["updated_at"])


def test_ac21_list_json_defaults_to_open_rows_and_filters_by_status_kind_campaign_and_limit(env, capsys):
    env.add_campaign("cr-2", title="Clip the Tour Podcast two", urls=["https://www.youtube.com/@x"], score=70.0)
    seed(env, 1, "new"), seed(env, 2, "queued"), seed(env, 3, "dismissed"), seed(env, 4, "used"), seed(env, 5, "expired")
    seed(env, 6, "new", kind="reference"), seed(env, 7, "new", cid="cr-2")
    def got(*extra):
        return ok_json(env, capsys, "research", "list", "--json", *extra)["suggestions"]
    assert {s["status"] for s in got()} == {"new", "queued"} and len(got()) == 4
    assert {s["status"] for s in got("--status", "dismissed,used")} == {"dismissed", "used"}
    assert {s["status"] for s in got("--status", "new,queued,used,dismissed,expired")} == {"new", "queued", "used", "dismissed", "expired"}
    assert {s["kind"] for s in got("--kind", "reference")} == {"reference"}
    assert {s["kind"] for s in got("--kind", "source")} == {"source"}
    assert {s["kind"] for s in got("--kind", "all")} == {"source", "reference"}
    assert {s["campaign_id"] for s in got("--campaign", "cr-2")} == {"cr-2"}
    assert len(got("--limit", "2")) == 2


def test_ac21_list_json_default_limit_is_20(env, capsys):
    for i in range(25):
        seed(env, i, score=float(i))
    assert len(ok_json(env, capsys, "research", "list", "--json")["suggestions"]) == 20


def test_ac6_list_order_is_queued_first_then_work_order_then_kind_then_score_then_id(renv_factory, capsys):
    env = renv_factory(research=dict(BIG))
    env.add_campaign("cr-1", title="Clip the Tour Podcast", urls=[TOUR_URL], score=80.0)
    env.add_campaign("cr-2", title="Clip the Tour Podcast two", urls=["https://www.youtube.com/@two"], score=70.0)
    env.add_campaign("cr-3", title="Clip the Tour Podcast three", urls=["https://www.youtube.com/@three"], score=60.0)
    env.add_campaign("cr-out", title="Clip the Tour Podcast gone", urls=["https://www.youtube.com/@gone"], score=90.0, status="done")
    expected = {}
    expected["queued"] = seed(env, 1, "queued", cid="cr-3", score=5.0)[1]
    expected["c1_tie_a"] = seed(env, 2, cid="cr-1", score=30.0, id="aaaaaaaaaaaa")[1]
    expected["c1_tie_b"] = seed(env, 3, cid="cr-1", score=30.0, id="bbbbbbbbbbbb")[1]
    expected["c1_low"] = seed(env, 4, cid="cr-1", score=10.0)[1]
    expected["c1_ref"] = seed(env, 5, cid="cr-1", kind="reference", score=99.0)[1]
    expected["c2"] = seed(env, 6, cid="cr-2", score=70.0)[1]
    expected["c3"] = seed(env, 7, cid="cr-3", score=40.0)[1]
    expected["out"] = seed(env, 8, cid="cr-out", score=95.0)[1]
    got = [s["id"] for s in ok_json(env, capsys, "research", "list", "--json", "--kind", "all")["suggestions"]]
    assert got == [expected[k] for k in ("queued", "c1_tie_a", "c1_tie_b", "c1_low", "c1_ref", "c2", "c3", "out")]


def test_ac6_the_human_list_block_has_the_documented_lines(env, capsys):
    url, rid = seed(env, 1, score=30.0, title="Episode 212, full interview", moments=MOMENTS,
                    reason="70 views an hour, 7.0x this channel's usual pace, posted 2 days ago.")
    rc, out, _ = run_cli(env, capsys, "research", "list")
    assert rc == 0
    no_dash(out)
    lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    assert lines[:5] == [
        " 1. source  30.0  Clip the Tour Podcast (contentrewards)",
        f"    Make clips from: Episode 212, full interview  {url}",
        "    Why: 70 views an hour, 7.0x this channel's usual pace, posted 2 days ago.",
        "    Moments: 11:55-13:17 (replay peak), 29:55-30:41",
        f"    id={rid}  status=new",
    ]


def test_ac6_a_human_block_without_moments_has_no_moments_line(env, capsys):
    seed(env, 1, score=12.0, title="No heatmap here", moments=[])
    rc, out, _ = run_cli(env, capsys, "research", "list")
    assert rc == 0 and "Moments:" not in out


def test_the_human_list_of_nothing_is_still_a_clean_exit(env, capsys):
    rc, out, _ = run_cli(env, capsys, "research", "list")
    assert rc == 0
    no_dash(out)


# ---------------------------------------------------------------------------------------------------------------
# show, queue, dismiss, restore, mark-used and their errors
# ---------------------------------------------------------------------------------------------------------------
def test_show_json_names_the_suggestion(env, capsys):
    url, rid = seed(env, 1, title="Episode 212", moments=MOMENTS)
    p = ok_json(env, capsys, "research", "show", rid, "--json")
    assert p["ok"] is True and rid in json.dumps(p) and url in json.dumps(p)


def test_queue_json_result_and_hints_file(env, capsys):
    url, rid = seed(env, 1, moments=MOMENTS, metrics={"duration_s": 3600})
    p = ok_json(env, capsys, "research", "queue", rid, "--mode", "app", "--json")
    assert p["ok"] is True
    assert {"id", "already_queued", "mode", "campaign_id", "source_url", "hints_file", "moment_hints", "reference_hooks"} <= set(p)
    assert (p["id"], p["already_queued"], p["mode"], p["campaign_id"], p["source_url"]) == (rid, False, "app", "cr-1", url)
    assert p["hints_file"] == str(env.home / "research" / "hints" / f"{rid}.json")
    doc = json.loads((env.home / "research" / "hints" / f"{rid}.json").read_text())
    assert doc == {"source_url": url, "campaign_id": "cr-1", "moment_hints": p["moment_hints"], "reference_hooks": []}
    assert p["moment_hints"] == [{"start_s": 715, "end_s": 797, "weight": 1.0}, {"start_s": 1795, "end_s": 1841, "weight": 0.6}]
    assert status_of(env, rid) == "queued"
    again = ok_json(env, capsys, "research", "queue", rid, "--mode", "app", "--json")
    assert again["already_queued"] is True and again["hints_file"] == p["hints_file"]


def test_queue_mode_auto_is_app_without_a_heartbeat_and_loop_with_a_fresh_one(env, capsys):
    from autoclip import db

    _u, a = seed(env, 1)
    _u, b = seed(env, 2)
    assert ok_json(env, capsys, "research", "queue", a, "--json")["mode"] == "app"
    db.kv_set(env.conn, "heartbeat", iso(NOW - timedelta(minutes=3)))
    env.conn.commit()
    assert ok_json(env, capsys, "research", "queue", b, "--mode", "auto", "--json")["mode"] == "loop"


def test_dismiss_restore_and_mark_used_commands(env, capsys):
    _u, a = seed(env, 1)
    assert ok_json(env, capsys, "research", "dismiss", a, "--json")["ok"] is True
    assert status_of(env, a) == "dismissed"
    assert ok_json(env, capsys, "research", "restore", a, "--json")["ok"] is True
    assert status_of(env, a) == "new"
    _u, q = seed(env, 2, "queued")
    assert ok_json(env, capsys, "research", "mark-used", q, "--json")["ok"] is True
    assert status_of(env, q) == "used"
    _u, q2 = seed(env, 3, "queued")
    ok_json(env, capsys, "research", "restore", q2, "--json")
    assert status_of(env, q2) == "new"


@pytest.mark.parametrize("cmd", ["show", "queue", "dismiss", "restore", "mark-used"])
def test_unknown_suggestion_error_code(env, capsys, cmd):
    fails(env, capsys, "research", cmd, "000000000000", "--json", error="unknown_suggestion")


def test_bad_state_error_codes(env, capsys):
    _u, new = seed(env, 1, "new")
    _u, used = seed(env, 2, "used")
    fails(env, capsys, "research", "restore", new, "--json", error="bad_state")
    fails(env, capsys, "research", "mark-used", new, "--json", error="bad_state")
    fails(env, capsys, "research", "dismiss", used, "--json", error="bad_state")
    assert status_of(env, new) == "new" and status_of(env, used) == "used"


def test_reference_not_queueable_error_code(env, capsys):
    _u, ref = seed(env, 1, kind="reference", title="proof clip")
    fails(env, capsys, "research", "queue", ref, "--json", error="reference_not_queueable")
    assert status_of(env, ref) == "new"


def test_queue_of_a_reference_with_a_related_source_returns_the_source_never_the_reference(env, capsys):
    src_url, src_id = seed(env, 1)
    ref_url, ref_id = seed(env, 2, kind="reference", related=src_url)
    p = ok_json(env, capsys, "research", "queue", ref_id, "--mode", "app", "--json")
    assert p["source_url"] == src_url and p["id"] == src_id and p["source_url"] != ref_url


def test_campaign_not_eligible_error_code(renv_factory, capsys):
    env = renv_factory(research=dict(BIG))
    env.add_campaign("cr-1", urls=[TOUR_URL], status="gated")
    _u, rid = seed(env, 1)
    fails(env, capsys, "research", "queue", rid, "--json", error="campaign_not_eligible")
    assert status_of(env, rid) == "new"


@pytest.mark.parametrize("argv", [("research", "list", "--kind", "bogus", "--json"),
                                  ("research", "list", "--limit", "many", "--json"),
                                  ("research", "queue", "--json")])
def test_bad_args_error_code(env, capsys, argv):
    rc, out, _ = run_cli(env, capsys, *argv)
    p = single_json_line(out)
    assert rc == 1 and p["ok"] is False and p["error"] == "bad_args"


# ---------------------------------------------------------------------------------------------------------------
# run through the real wrapper
# ---------------------------------------------------------------------------------------------------------------
def run_world(renv_factory, monkeypatch, *, n=1):
    env = renv_factory(research=dict(BIG))
    fx = FakeExtractor(env.vt)
    for i in range(n):
        w = add_case_channel(fx, f"cli{i}", FAST)
        env.add_campaign(f"cr-{i + 1}", title=f"Clip the Tour Podcast {i + 1}", urls=[w.url], score=80.0 - 10 * i)
    boundary = install_ytdlp(monkeypatch, fx)
    return env, fx, boundary


def test_run_json_prints_one_line_exits_0_and_the_list_shows_the_new_rows(renv_factory, monkeypatch, capsys):
    env, fx, boundary = run_world(renv_factory, monkeypatch)
    p = ok_json(env, capsys, "research", "run", "--json")
    assert p["ok"] is True
    assert fx.total > 0 and boundary.options
    listed = ok_json(env, capsys, "research", "list", "--json")
    assert listed["last_run"]["status"] == "ok" and listed["last_run"]["finished_at"].endswith("Z")
    assert isinstance(listed["last_run"]["stats"], dict)
    assert [s["score"] for s in listed["suggestions"]] == [30.0]
    assert listed["suggestions"][0]["reason"].startswith("70 views an hour, 7.0x this channel's usual pace, posted 2 days ago.")


def test_run_json_stays_one_line_even_when_requests_fail_and_things_get_logged(renv_factory, monkeypatch, capsys):
    env, fx, _b = run_world(renv_factory, monkeypatch, n=2)
    fx.fail("network", contains="cli1")
    rc, out, _ = run_cli(env, capsys, "research", "run", "--json")
    single_json_line(out)
    assert rc == 0, "a partial run is not a failure"


def test_a_rate_limited_run_exits_0_and_list_json_shows_the_cooldown(renv_factory, monkeypatch, capsys):
    env, fx, _b = run_world(renv_factory, monkeypatch, n=2)
    fx.fail("rate_limited", contains="cli1")
    rc, out, _ = run_cli(env, capsys, "research", "run", "--json")
    single_json_line(out)
    assert rc == 0
    p = ok_json(env, capsys, "research", "list", "--json")
    assert p["last_run"]["status"] == "rate_limited"
    assert [c["host"] for c in p["cooldowns"]] == ["youtube.com"]
    assert abs((parse_ts(p["cooldowns"][0]["until"]) - (NOW + hours(2))).total_seconds()) <= 60
    assert p["cooldowns"][0]["until"].endswith("Z")
    assert p["last_run"]["stats"]["rate_limited_hosts"] == ["youtube.com"]


def test_run_options_campaign_limit_offline_and_refresh(renv_factory, monkeypatch, capsys):
    env, fx, _b = run_world(renv_factory, monkeypatch, n=3)
    ok_json(env, capsys, "research", "run", "--campaign", "cr-2", "--json")
    assert {s["campaign_id"] for s in ok_json(env, capsys, "research", "list", "--json")["suggestions"]} == {"cr-2"}
    ok_json(env, capsys, "research", "run", "--limit", "1", "--json")
    assert len({s["campaign_id"] for s in ok_json(env, capsys, "research", "list", "--json")["suggestions"]}) == 2
    fx.reset_calls()
    ok_json(env, capsys, "research", "run", "--offline", "--json")
    assert fx.total == 0
    ok_json(env, capsys, "research", "run", "--json")
    fx.reset_calls()
    ok_json(env, capsys, "research", "run", "--json")
    assert fx.total == 0, "inside the cache TTL"
    ok_json(env, capsys, "research", "run", "--refresh", "--json")
    assert fx.total > 0


def test_ac15_the_bare_research_command_runs_then_lists_the_top_ten_in_plain_words(renv_factory, monkeypatch, capsys):
    env, fx, _b = run_world(renv_factory, monkeypatch)
    rc, out, _ = run_cli(env, capsys, "research")
    assert rc == 0 and fx.total > 0
    no_dash(out)
    assert " 1. source  30.0  Clip the Tour Podcast 1 (contentrewards)" in out
    assert "Why: 70 views an hour, 7.0x this channel's usual pace, posted 2 days ago." in out


def test_busy_run_reports_busy(renv_factory, monkeypatch, capsys):
    from autoclip.post.browser import file_lock

    env, fx, _b = run_world(renv_factory, monkeypatch)
    with file_lock(env.home / "locks" / "research.lock", wait_seconds=0):
        rc, out, _ = run_cli(env, capsys, "research", "run", "--json")
    p = single_json_line(out)
    assert p.get("error") == "busy" or p.get("status") == "busy"
    assert fx.total == 0


def test_a_module_that_cannot_be_imported_gives_exit_code_2(env, capsys, monkeypatch):
    import autoclip

    monkeypatch.setitem(sys.modules, "autoclip.research", None)
    monkeypatch.delattr(autoclip, "research", raising=False)
    rc, out, _ = run_cli(env, capsys, "research", "list", "--json")
    assert rc == 2


# ---------------------------------------------------------------------------------------------------------------
# connections commands
# ---------------------------------------------------------------------------------------------------------------
def fake_browser(env, monkeypatch, timeline):
    from autoclip.post import browser

    op = FakeOpener(env.vt, timeline)
    _patch_everywhere(monkeypatch, browser.open_profile, op)
    return op


def stored(env, marketplace="contentrewards"):
    rows = env.rows("SELECT * FROM marketplace_connections WHERE marketplace=?", (marketplace,))
    return rows[0] if rows else None


def test_connections_json_lists_all_three_marketplaces(env, capsys):
    p = ok_json(env, capsys, "connections", "--json")
    text = json.dumps(p)
    assert p["ok"] is True
    for name in ("contentrewards", "vyro", "clipster"):
        assert name in text
    assert text.count("not_connected") >= 3


def test_connections_check_reads_the_login_state_without_clicking(env, capsys, monkeypatch):
    op = fake_browser(env, monkeypatch, LOGGED_IN)
    p = ok_json(env, capsys, "connections", "--check", "contentrewards", "--json")
    assert p["ok"] is True and stored(env)["status"] == "connected"
    assert op.interactions == [] and len(op.calls) == 1
    assert env.rows("SELECT COUNT(*) AS n FROM account_events")[0]["n"] == 0


def test_e30_connections_check_under_pause_opens_nothing(env, capsys, monkeypatch):
    op = fake_browser(env, monkeypatch, LOGGED_IN)
    (env.home / "PAUSE").write_text("paused by the owner")
    rc, out, _ = run_cli(env, capsys, "connections", "--check", "--json")
    assert op.calls == []
    row = stored(env)
    assert row is None or row["status"] != "connected"


def test_connect_command_waits_for_the_owner_and_reports_connected(env, capsys, monkeypatch):
    from researchkit import LOGIN_LINK

    op = fake_browser(env, monkeypatch, [(0.0, LOGIN_LINK), (9.0, LOGGED_IN)])
    p = ok_json(env, capsys, "connect", "contentrewards", "--timeout-s", "60", "--json")
    assert p["ok"] is True and stored(env)["status"] == "connected"
    assert op.interactions == []


def test_disconnect_command(env, capsys, monkeypatch):
    fake_browser(env, monkeypatch, LOGGED_IN)
    ok_json(env, capsys, "connections", "--check", "contentrewards", "--json")
    p = ok_json(env, capsys, "disconnect", "contentrewards", "--json")
    assert p["ok"] is True and stored(env)["status"] == "not_connected"


@pytest.mark.parametrize("argv", [("connect", "tiktokrewards", "--json"), ("disconnect", "tiktokrewards", "--json"),
                                  ("connections", "--check", "tiktokrewards", "--json")])
def test_unknown_marketplace_error_code(env, capsys, monkeypatch, argv):
    op = fake_browser(env, monkeypatch, LOGGED_IN)
    fails(env, capsys, *argv, error="unknown_marketplace")
    assert op.calls == []
