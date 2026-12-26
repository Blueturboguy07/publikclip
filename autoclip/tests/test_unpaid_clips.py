"""A clip for no campaign goes out through the normal post stage, word for word, and is never submitted anywhere."""
from __future__ import annotations

import hashlib
import json

import pytest

from autoclip import db, unpaid
from fleetkit import ONE, fleet_accounts, pick_fleet, prior_posts, ready, run_passes
from loopkit import neutralize_stages

LICENCE = "License: CC BY 3.0, https://creativecommons.org/licenses/by/3.0/"
CAPTION = ("Shakira was seven when her family lost almost everything. This is the promise she made to herself.\n\n"
           'Video: "Shakira: They Said I Sang Like a Goat" by World Economic Forum\n'
           "https://www.youtube.com/watch?v=l0Uo3rDQHvo\n" + LICENCE + "\n"
           "Changes: shortened, cropped, captions and headline added. Not endorsed by the World Economic Forum or Shakira.")
STORY = [{"type": "storyline", "adds_info": True, "text": "five parts of one answer"}]


@pytest.fixture
def fleet(make_env, monkeypatch, public):
    public.result = True
    env = make_env(fleet_accounts())
    neutralize_stages(monkeypatch)
    pick_fleet(env)
    return env


def store(env, tmp_path, account="ig_a", clip_id="free1", layers=STORY, caption=CAPTION, **kw):
    src = tmp_path / f"{clip_id}-src.mp4"
    src.write_bytes(b"video " + clip_id.encode())
    return unpaid.add(env.conn, env.cfg, clip_id, src, account, caption, ["#shakira", "#music", "#interview", "#reels"],
                      "The promise Shakira made to herself at seven", sha256=hashlib.sha256(src.read_bytes()).hexdigest(),
                      licence=LICENCE, layers=layers, duration_s=30.7, **kw)


def calls_for(spy, account):
    return [c for c in spy.calls if c["account_id"] == account]


def test_it_posts_word_for_word_on_its_account_only_and_is_never_submitted(fleet, tmp_path, monkeypatch):
    clip = store(fleet, tmp_path, before_paid=True)
    paid = ready(fleet, tmp_path, "paid", "ig_a", 99, ONE)
    spy = run_passes(fleet, monkeypatch, minutes=120)
    mine = [c for c in spy.calls if str(c["video_path"]) == clip.path]
    assert [c["account_id"] for c in mine] == ["ig_a"]
    assert mine[0]["caption"] == CAPTION + "\n\n#shakira #music #interview", "#reels is on the banned list"
    assert str(calls_for(spy, "ig_a")[0]["video_path"]) != str(paid), "before_paid goes first"
    post = fleet.conn.execute("SELECT id, status FROM posts WHERE clip_id='free1'").fetchone()
    assert post["status"] == "published"
    assert fleet.conn.execute("SELECT COUNT(*) FROM submissions WHERE post_id=?", (post["id"],)).fetchone()[0] == 0
    assert db.get_clip(fleet.conn, "free1") and fleet.rows("SELECT status FROM clips WHERE id='free1'") == [("posted",)]


def test_without_before_paid_a_paid_clip_wins_and_it_fills_an_empty_slot(fleet, tmp_path, monkeypatch):
    clip = store(fleet, tmp_path)
    paid = ready(fleet, tmp_path, "paid", "ig_a", 60, ONE)
    spy = run_passes(fleet, monkeypatch, minutes=120)
    assert str(calls_for(spy, "ig_a")[0]["video_path"]) == str(paid)
    fleet.conn.execute("DELETE FROM posts")
    fleet.conn.execute("UPDATE clips SET status='failed' WHERE id!='free1'")
    fleet.conn.commit()
    assert unpaid.pick(fleet.conn, fleet.cfg.account("ig_a"), before_paid=False)[0].id == clip.id


@pytest.mark.parametrize("spoil", ["layer", "changed", "gone", "posted", "attempts", "account"])
def test_the_clip_checks_hold_it(fleet, tmp_path, spoil):
    clip = store(fleet, tmp_path, layers=[] if spoil == "layer" else STORY)
    acct = fleet.cfg.account("ig_b" if spoil == "account" else "ig_a")
    if spoil == "changed":
        open(clip.path, "ab").write(b"x")
    elif spoil == "gone":
        __import__("os").remove(clip.path)
    elif spoil == "posted":
        fleet.conn.execute("INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) "
                           "VALUES('free1','ig_a','instagram','k','unknown')")
    elif spoil == "attempts":
        db.kv_set(fleet.conn, "post_attempts:free1:ig_a", "3")
    assert unpaid.pick(fleet.conn, acct, before_paid=False) is None


def test_the_licence_line_and_the_checked_file_are_required(fleet, tmp_path):
    with pytest.raises(ValueError, match="licence"):
        store(fleet, tmp_path, caption="no credit here")
    f = tmp_path / "a.mp4"
    f.write_bytes(b"a")
    with pytest.raises(ValueError, match="sha256"):
        unpaid.add(fleet.conn, fleet.cfg, "x", f, "ig_a", CAPTION, [], "t", sha256="0" * 64, licence=LICENCE,
                   layers=STORY, duration_s=1.0)
    assert fleet.rows("SELECT id FROM clips") == []


def test_a_failed_attempt_leaves_it_waiting_and_the_daily_pace_holds(fleet, tmp_path, monkeypatch):
    from autoclip import loop
    clip = store(fleet, tmp_path, before_paid=True)
    acct = fleet.cfg.account("ig_a")
    monkeypatch.setattr(loop, "_slot_ready", lambda *a: False)
    from loopkit import utcnow
    assert loop._account_verdict(fleet.conn, fleet.cfg, acct, utcnow())[1] == "no pacing slot"
    from autoclip import post
    from autoclip.types import PostResult
    monkeypatch.setattr(post, "post", lambda *a, **k: PostResult(status="failed_safe", error="x"))
    loop._do_post(fleet.conn, fleet.cfg, acct, clip, "c", [], utcnow())
    assert fleet.rows("SELECT status FROM clips WHERE id='free1'") == [(unpaid.STATUS,)]
