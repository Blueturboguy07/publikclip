"""R13 and R14 (docs/INVARIANTS.md): --show prints what the post path hands over; set and clear see a post that starts
while they work; the post path takes caption and title from one reading."""
from __future__ import annotations

import sqlite3
import threading

import pytest

from exactkit import CAPTION, HOOKS, PLATFORMS, TITLE, ec, make_world, paid, post_until_tried


@pytest.fixture
def w(make_env, monkeypatch, tmp_path):
    return make_world(make_env, monkeypatch, tmp_path)


# ---------------------------------------------------------------------------------------------------------------- R13
BOT_HOOKS = (
    HOOKS[0],
    "The streamer explains that the loot was never worth it and",
    "He shows why nobody leaves the bunker alive",
    "Two enemies and one bullet left <watch> this",
)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("hook", BOT_HOOKS)
def test_ec1_show_prints_the_bots_own_text_as_the_site_gets_it(w, capsys, platform, hook):
    from autoclip import cli

    cid = paid(w, platform=platform, hook=hook)
    capsys.readouterr()
    assert cli.main(["exact-caption", cid, "--show"]) == 0
    shown = capsys.readouterr().out
    tries = post_until_tried(w, cid)
    assert tries, "the clip was never posted, there is nothing to compare with"
    assert tries[0]["text"] in shown, f"handed to the site:\n{tries[0]['text']}\n\nshown:\n{shown}"
    if platform == "youtube":
        assert tries[0]["title"] in shown


# ---------------------------------------------------------------------------------------------------------------- R14
def while_a_post_starts(w, cid: str, call) -> list:
    """Run `call(conn)` while another process has a post of the clip half written; that post then commits. Returns what
    the call raised. A call that looks first and writes later, outside one transaction, does not see the post."""
    from autoclip import db

    ready, go, raised = threading.Event(), threading.Event(), []

    def run():
        conn = db.connect(w.cfg)
        try:
            ready.set()
            go.wait(10)
            try:
                call(conn)
            except Exception as e:  # noqa: BLE001  (handed to the test)
                raised.append(e)
        finally:
            conn.close()

    thread = threading.Thread(target=run)
    thread.start()
    assert ready.wait(10)
    other = sqlite3.connect(str(w.cfg.db_path), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,?)",
                  (int(cid), "ig1", "instagram", f"race-{cid}", "pending"))
    go.set()
    threading.Event().wait(1.0)  # not time.sleep: the world makes that a no-op
    other.execute("COMMIT")
    other.close()
    thread.join(20)
    assert not thread.is_alive()
    return raised


def test_ec2_set_sees_a_post_that_starts_in_between(w):
    cid = paid(w)
    module = ec()
    raised = while_a_post_starts(w, cid, lambda conn: module.set(conn, cid, CAPTION, TITLE))
    assert module.get(w.conn, cid) is None, "stored although a post of the clip had started"
    assert [type(e) for e in raised] == [ValueError], raised


def test_ec2_clear_sees_a_post_that_starts_in_between(w):
    cid = paid(w)
    module = ec()
    module.set(w.conn, cid, CAPTION, TITLE)
    raised = while_a_post_starts(w, cid, lambda conn: module.clear(conn, cid))
    assert module.get(w.conn, cid) == (CAPTION, TITLE), "removed although a post of the clip had started"
    assert [type(e) for e in raised] == [ValueError], raised


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("readings_before_the_change", [1, 2, 3, 4, 5, 6])
def test_ec1_caption_and_title_come_from_one_reading(w, monkeypatch, platform, readings_before_the_change):
    """The stored pair is replaced between two readings of it: what goes out is one pair or the other, never halves."""
    module = ec()
    cid = paid(w, platform=platform)
    module.set(w.conn, cid, CAPTION, TITLE)
    new = (CAPTION.replace("exfil", "helicopter"), "Stay for the helicopter?")
    seen = []

    def get(_conn, clip_id):
        if str(clip_id) != cid:
            return None
        seen.append(1)
        return (CAPTION, TITLE) if len(seen) <= readings_before_the_change else new

    monkeypatch.setattr(module, "get", get)
    w.run(30, stages=("post",))
    tries = w.tries(cid)
    assert tries, "never posted"
    assert seen, "the post path did not read the pair through exactcaption.get, so nothing was tested"
    for t in tries:
        pair = (t["text"], t["title"] if platform == "youtube" else None)
        assert pair in [(c, h if platform == "youtube" else None) for c, h in ((CAPTION, TITLE), new)], pair


def change_under_the_post(w, monkeypatch, cid: str, pair: tuple, later: tuple, first_readings: int) -> dict:
    """While `post.post` runs and `flap["on"]`, the stored pair is `pair` for the first readings and `later` after."""
    from autoclip import post

    module, real_get, real_post = ec(), ec().get, post.post
    flap = {"on": True, "inside": None, "posts": 0}

    def get(conn, clip_id):
        if str(clip_id) != cid:
            return real_get(conn, clip_id)
        if not flap["on"] or flap["inside"] is None:
            return pair
        flap["inside"] += 1
        return pair if flap["inside"] <= first_readings else later

    def wrapped(*a, **k):
        flap["inside"], flap["posts"] = 0, flap["posts"] + 1
        try:
            return real_post(*a, **k)
        finally:
            flap["inside"] = None

    monkeypatch.setattr(module, "get", get)
    monkeypatch.setattr(post, "post", wrapped)
    return flap


OTHER = (CAPTION.replace("exfil", "helicopter"), "Stay for the helicopter?")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_the_post_call_reads_the_pair_once(w, monkeypatch, platform):
    """A second reading could bring a pair nobody checked: here one without the campaign's mention."""
    bad = ("Nothing in here names anyone. #Ad", "Unchecked")
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    flap = change_under_the_post(w, monkeypatch, cid, (CAPTION, TITLE), bad, first_readings=1)
    w.run(30, stages=("post",))
    assert flap["posts"], "never posted"
    for t in w.tries(cid):
        assert t["text"] == CAPTION
        if platform == "youtube":
            assert t["title"] == TITLE
    assert w.tries(cid)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec3_a_caption_that_keeps_changing_costs_no_wait_no_strike_and_no_try(w, monkeypatch, platform):
    """Eight passes in a row the pair is replaced between the check and the post. The pass after it has settled posts."""
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    flap = change_under_the_post(w, monkeypatch, cid, (CAPTION, TITLE), OTHER, first_readings=0)
    for _ in range(200):  # up to the eighth time the post was called
        if flap["posts"] >= 8:
            break
        w.run(0, stages=("post",))
    assert flap["posts"] == 8, f"the post was called {flap['posts']} times: something made it wait or give up"
    assert w.tries(cid) == [], "something was uploaded although the text had changed"
    flap["on"] = False
    w.run(0, stages=("post",))
    assert [t["text"] for t in w.tries(cid)] == [CAPTION], "the next pass did not post"
