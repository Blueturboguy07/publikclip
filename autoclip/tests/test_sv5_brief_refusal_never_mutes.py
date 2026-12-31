"""SV5: a campaign refusal of one clip never stops a platform (docs/INVARIANTS.md, "Source verdicts").

Written from the rule. The posting stage runs for real; only the upload itself (autoclip.post.post) is a stand-in.
"""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from conftest import iso, make_campaign
from loopkit import pick_campaign, seed_ready_clip
from selfimprovekit import NOW, insert_signature, set_status, sig_row
from test_selfheal_loop import install_post, post_result, rows, signatures

VERIFY = "Clipster check could not verify row 6. Use a different video for every post you submit"
BREAKS = "Clipster check breaks row 2: the on screen text must name the streamer"
REFUSALS = [VERIFY, BREAKS]
PHRASES = ["clipster check could not verify", "clipster check breaks"]
ORDINARY = "Timeout 30000ms exceeded. waiting for selector \"button[aria-label='Share']\""
LANE = "post:youtube"
MUTING = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")
FAR = datetime(2030, 1, 1, tzinfo=timezone.utc)
YT = ["yt1", "yt2", "yt3", "yt4"]


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env):
    created = iso(NOW - timedelta(days=12))
    e = make_env([{"id": a, "platform": "youtube", "niche": "podcasts", "created_at": created} for a in YT])
    pick_campaign(e, make_campaign(platforms=["youtube"], cpm_by_platform={"youtube": 3.0}))
    return e


def add_clip(env, tmp_path, name):
    path = tmp_path / f"{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + name.encode() + b"\x00" * 2048)
    return seed_ready_clip(env, path=path, platform="youtube")


class Stage:
    """Drives loop.post_stage and remembers which account was asked to upload what."""

    def __init__(self, env, loop, monkeypatch, tmp_path, error):
        self.env, self.loop, self.hour = env, loop, 0
        self.first = add_clip(env, tmp_path, "first")
        self.stub = install_post(monkeypatch, post_result("failed_safe", error))

    def run(self, account):
        before = len(self.stub.calls)
        self.loop.post_stage(self.env.conn, self.env.cfg, now=NOW + timedelta(hours=self.hour), account_id=account)
        self.hour += 7
        return self.stub.calls[before:]

    def refuse_three_times(self):
        for account in YT[:3]:
            calls = self.run(account)
            assert [c["account_id"] for c in calls] == [account], f"{account} was not asked to upload"
        assert len(self.stub.calls) == 3

    def posts(self):
        return rows(self.env, "SELECT * FROM posts ORDER BY rowid")


@pytest.mark.parametrize("error", [*REFUSALS, VERIFY.upper(), f"publikclip: {BREAKS.lower()}"],
                         ids=["could not verify", "breaks", "upper case", "prefixed lower case"])
def test_SV5_three_refusals_of_one_clip_leave_youtube_posting(env, loop, sh, monkeypatch, tmp_path, error):
    stage = Stage(env, loop, monkeypatch, tmp_path, error)
    stage.refuse_three_times()

    assert sh.lane_muted(env.conn, LANE) is None
    (row,) = signatures(env)  # the failure is recorded
    assert row["lane"] == LANE and row["status"] not in MUTING and row["count"] <= 1, row
    assert [p["status"] for p in stage.posts()] == ["failed_safe"] * 3

    second = add_clip(env, tmp_path, "second")
    stage.stub.outcomes = [post_result("published")]
    stage.stub.calls.clear()
    calls = stage.run("yt4")
    assert [c["account_id"] for c in calls] == ["yt4"]
    published = [p for p in stage.posts() if p["status"] == "published"]
    assert len(published) == 1 and published[0]["account_id"] == "yt4", published
    assert second != stage.first


def posting_goes_on(env, sh, stage, tmp_path):
    assert sh.lane_muted(env.conn, LANE) is None
    add_clip(env, tmp_path, "second")
    stage.stub.outcomes = [post_result("published")]
    assert [c["account_id"] for c in stage.run("yt4")] == ["yt4"]
    assert [p["account_id"] for p in stage.posts() if p["status"] == "published"] == ["yt4"]


@pytest.mark.parametrize("error", REFUSALS, ids=["could not verify", "breaks"])
def test_SV5_the_count_stays_at_its_first_value_1(env, loop, sh, monkeypatch, tmp_path, error):
    stage = Stage(env, loop, monkeypatch, tmp_path, error)
    stage.refuse_three_times()
    (row,) = signatures(env)
    assert row["count"] == 1, row
    for i in range(7):  # however many refusals follow
        sh.capture(env.conn, env.cfg, "post", None, message=error, lane=LANE, now=NOW + timedelta(days=1, minutes=3 * i))
    (row,) = signatures(env)
    assert row["count"] == 1 and row["status"] not in MUTING, row
    posting_goes_on(env, sh, stage, tmp_path)


def test_SV5_a_refusal_that_names_row_502_records_nothing_and_posting_goes_on(env, loop, sh, monkeypatch, tmp_path):
    stage = Stage(env, loop, monkeypatch, tmp_path, "Clipster check could not verify row 502")
    stage.refuse_three_times()
    assert signatures(env) == []
    posting_goes_on(env, sh, stage, tmp_path)


@pytest.mark.parametrize("error", REFUSALS, ids=["could not verify", "breaks"])
def test_SV5_the_limit_of_3_attempts_per_clip_and_account_stays(env, loop, sh, monkeypatch, tmp_path, error):
    stage = Stage(env, loop, monkeypatch, tmp_path, error)
    for _ in range(8):
        stage.run("yt1")
    assert 1 <= len(stage.stub.calls) <= 3, len(stage.stub.calls)
    assert sh.lane_muted(env.conn, LANE) is None


@pytest.mark.parametrize("error", [ORDINARY, "Clipster submit button is missing", "could not verify the upload form"],
                         ids=["selector", "other Clipster error", "near miss"])
def test_SV5_other_errors_still_mute_after_3(env, loop, sh, monkeypatch, tmp_path, error):
    stage = Stage(env, loop, monkeypatch, tmp_path, error)
    stage.refuse_three_times()
    (row,) = signatures(env)
    assert row["count"] == 3 and row["status"] == "muted", row
    assert sh.lane_muted(env.conn, LANE) == row["sig"]
    add_clip(env, tmp_path, "second")
    assert stage.run("yt4") == []


def planted(env, sig, text, status="muted", muted_at=NOW):
    insert_signature(env.conn, sig, stage="post", lane=LANE, status=status, count=3, muted_at=muted_at)
    set_status(env.conn, sig, status, error_type="RuntimeError", error_norm=text)


@pytest.mark.parametrize("status", MUTING)
@pytest.mark.parametrize("error", REFUSALS, ids=["could not verify", "breaks"])
def test_SV5_an_already_muted_lane_is_released(env, sh, status, error):
    planted(env, "aaaa00000001", error, status)
    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000001"]
    assert sig_row(env.conn, "aaaa00000001")["status"] == "verified"
    assert sh.lane_muted(env.conn, LANE) is None
    assert sh.release_verdict_mutes(env.conn, env.cfg) == []


def test_SV5_posting_goes_on_after_the_release(env, loop, sh, monkeypatch, tmp_path):
    stage = Stage(env, loop, monkeypatch, tmp_path, ORDINARY)
    stage.stub.outcomes = [post_result("published")]
    planted(env, "aaaa00000002", VERIFY)
    assert stage.run("yt1") == [], "setup: the lane is muted"
    sh.release_verdict_mutes(env.conn, env.cfg)
    assert [c["account_id"] for c in stage.run("yt1")] == ["yt1"]


@pytest.mark.parametrize("error", REFUSALS, ids=["could not verify", "breaks"])
def test_SV5_a_stop_the_owner_set_by_hand_stays(env, sh, error):
    planted(env, "aaaa00000003", error, muted_at=FAR)
    before = sig_row(env.conn, "aaaa00000003")["muted_at"]
    assert sh.release_verdict_mutes(env.conn, env.cfg) == []
    row = sig_row(env.conn, "aaaa00000003")
    assert (row["status"], row["muted_at"]) == ("muted", before)
    assert sh.lane_muted(env.conn, LANE) == "aaaa00000003"


@pytest.mark.parametrize("error", REFUSALS, ids=["could not verify", "breaks"])
def test_SV5_a_hand_stop_in_its_last_hour_stays(env, sh, error):
    end = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=30)
    planted(env, "aaaa00000006", error, muted_at=end)
    stored = sig_row(env.conn, "aaaa00000006")["muted_at"]  # HM1 marks the stored text of the end time
    assert sh.hand_stop(env.conn, "aaaa00000006", stored, end - timedelta(hours=2)), "setup: seen as a hand stop"
    env.conn.commit()
    assert sh.release_verdict_mutes(env.conn, env.cfg) == []
    assert sig_row(env.conn, "aaaa00000006")["status"] == "muted"


def test_SV5_the_release_leaves_an_unrelated_stop(env, sh):
    planted(env, "aaaa00000004", VERIFY)
    planted(env, "aaaa00000005", ORDINARY)
    assert sh.release_verdict_mutes(env.conn, env.cfg) == ["aaaa00000004"]
    assert sig_row(env.conn, "aaaa00000005")["status"] == "muted"


_AROUND = st.text(alphabet="qzxjk 0123456789.:", max_size=20)


@st.composite
def refusal(draw):
    phrase = draw(st.sampled_from(PHRASES))
    ups = draw(st.lists(st.booleans(), min_size=len(phrase), max_size=len(phrase)))
    cased = "".join(c.upper() if u else c for c, u in zip(phrase, ups))
    return draw(_AROUND) + cased + draw(_AROUND)


def test_SV5_property_no_number_of_refusals_mutes(env, sh):
    @seed(20261230)
    @settings(max_examples=60, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(st.lists(refusal(), min_size=1, max_size=9), st.sampled_from(["instagram", "youtube", "tiktok"]),
           st.booleans())
    def run(errors, platform, same_text):
        env.conn.execute("DELETE FROM fix_signatures")
        env.conn.execute("DELETE FROM fix_bundles")
        env.conn.commit()
        lane = f"post:{platform}"
        for i, error in enumerate(errors):
            res = sh.capture(env.conn, env.cfg, "post", None, message=errors[0] if same_text else error, lane=lane,
                             now=NOW + timedelta(minutes=3 * i))
            assert res is None or not res.muted, (error, res)
        assert sh.lane_muted(env.conn, lane) is None, errors
        assert all(r["count"] <= 1 and r["status"] not in MUTING for r in signatures(env)), signatures(env)
        # the same text on a lane muted before this rule is released
        insert_signature(env.conn, "bbbb00000001", stage="post", lane=lane, status="muted", count=3, muted_at=NOW)
        set_status(env.conn, "bbbb00000001", "muted", error_type="RuntimeError", error_norm=errors[0])
        assert sh.release_verdict_mutes(env.conn, env.cfg) == ["bbbb00000001"], errors[0]
        assert sh.lane_muted(env.conn, lane) is None

    run()
