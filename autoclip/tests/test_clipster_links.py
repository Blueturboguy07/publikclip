"""Clipster: which account a clip may go to (CL1), and what happens while an account has to be reconnected (CL2).

The Clipster site is a fake HTTP API (`Clipster`) under the real submitter, so the account list the bot remembers is
the one the submitter read. Uploads run against the fake sites of unpaidkit.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from unpaidkit import World, account

UUID = "0f0e0d0c-1111-4222-8333-0123456789ab"
SETTINGS = dict(deadline=None, derandomize=True, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
MIN = timedelta(minutes=1)


class Clipster:
    """`accounts[handle] = {"platform", "connected"}`. A post is only taken when its account is connected."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.accounts: dict[str, dict] = {}
        self.asked: list = []       # (minute, "eligibility")
        self.taken: list = []       # (minute, url)

    def handle_of(self, url: str) -> str:
        code = url.rstrip("/").rsplit("/", 1)[-1]
        acct = next((r["account"] for r in self.w.site.live if r.get("code") == code), None)
        return f"{acct}.clips" if acct else self.urls[url]

    urls: dict[str, str] = {}

    def _payload(self) -> dict:
        rows = [{"platform": a["platform"], "username": a.get("shown", h), "oauth_connected": a["connected"],
                 "eligible": a["connected"]} for h, a in self.accounts.items()]
        return {"data": {"eligible": any(a["connected"] for a in self.accounts.values()), "accounts": rows}}

    def get(self, url, **_k):
        assert "account-eligibility" in url, url
        self.asked.append(self.w.now)
        return 200, self._payload()

    def post(self, url, json=None, **_k):
        if url.endswith("/submissions/check"):
            who = self.accounts.get(self.handle_of(json["content_url"]))
            if not who or not who["connected"]:
                return 400, {"valid": False, "message": "Please reconnect your social account to submit this clip"}
            return 200, {"valid": True}
        assert url.endswith("/submissions-async"), url
        link = json["content_list"][0]["content_url"]
        assert self.accounts[self.handle_of(link)]["connected"]
        self.taken.append((self.w.now, link))
        return 200, {"id": f"req-{len(self.taken)}"}

    def install(self, monkeypatch) -> "Clipster":
        from autoclip import connections
        from autoclip.scout import clipster as scout_clipster
        from autoclip.submit import clipster
        from autoclip.submit._profile_auth import JsonApiAdapter

        monkeypatch.setattr(clipster, "build_clipster_client",
                            lambda *_a, **_k: (JsonApiAdapter(self, clipster.CLIPSTER_API_BASE), None))
        monkeypatch.setattr(scout_clipster, "reread", lambda camp, _now_iso: camp)
        c = self.w.conn
        c.execute("INSERT OR REPLACE INTO marketplace_connections(marketplace, profile_dir, status, detail, last_checked_at, "
                  "last_connected_at, created_at) VALUES('clipster', ?, 'connected', '', ?, ?, ?)",
                  (str(connections.profile_dir_for(self.w.cfg, "clipster")), *[self.w.now.isoformat()] * 3))
        c.commit()
        return self


def start(make_env, monkeypatch, tmp_path, *, linked=None, accounts=None, name="home") -> tuple[World, Clipster]:
    w = World(make_env, monkeypatch, tmp_path, accounts, name=name, fake_desk=False)
    api = Clipster(w).install(monkeypatch)
    for h, (platform, connected) in (linked or {}).items():
        api.accounts[h] = dict(platform=platform, connected=connected)
    return w, api


def _write_brief_proof(w: World, clip_id: str) -> None:
    from autoclip import clipsterbrief, db

    row = w.rows("SELECT campaign_id, path FROM clips WHERE id=?", (clip_id,))[0]
    camp = db.get_campaign(w.conn, row[0])
    p = Path(row[1])
    ev_path = p.with_suffix(".evidence.json")
    ev = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.is_file() else {}
    ev["clipster_brief_revision"] = clipsterbrief.revision(camp)
    ev["clip_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    ev_path.write_text(json.dumps(ev), encoding="utf-8")


def clipster_clip(w: World, name: str, platform: str = "instagram", **kw) -> str:
    from autoclip import clipsterbrief

    sf = dict(kw.pop("score_factors", None) or {})
    sf.setdefault("clipster_brief", clipsterbrief.snapshot([], complete=True))
    kw.setdefault("min_views", 0)
    camp_id = kw.pop("campaign", f"clipster-{UUID[:-2]}{'01' if platform == 'instagram' else '02'}")
    cid = w.add_paid(name, platform, campaign=camp_id, source="clipster",
                     required_tags=[], required_mentions=[], score_factors=sf, **kw)
    _write_brief_proof(w, cid)
    return cid


def clipster_post(w: World, name: str, acct: str, *, minutes_ago: float = 0) -> int:
    """A Clipster clip that went live on `acct` some minutes ago and was not submitted yet."""
    platform = w.platforms[acct]
    cid = clipster_clip(w, name, platform)
    camp_id, path = w.rows("SELECT campaign_id, path FROM clips WHERE id=?", (cid,))[0]
    url = f"https://www.instagram.com/reel/{name}/" if platform == "instagram" else f"https://www.youtube.com/shorts/{name}"
    pid = w.env.seed.post(acct, w.now - timedelta(minutes=minutes_ago), platform=platform, campaign_id=camp_id,
                          key=f"k-{name}", video_path=path, post_url=url, post_id=name)
    dummy_cid = w.rows("SELECT clip_id FROM posts WHERE id=?", (pid,))[0][0]
    w.conn.execute("UPDATE posts SET clip_id=? WHERE id=?", (cid, pid))
    if str(dummy_cid) != str(cid):
        w.conn.execute("DELETE FROM clips WHERE id=?", (dummy_cid,))
    w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    w.conn.commit()
    Clipster.urls = {**Clipster.urls, url: f"{acct}.clips"}
    return pid


def read_list(w: World, api: Clipster, names: list[str]) -> None:
    """Clipster is asked once and answers with these accounts, as it does during any submission."""
    from autoclip import db, submit

    keep, api.accounts = api.accounts, {n: dict(platform="instagram", connected=False, shown=n) for n in names}
    probe_camp_id = f"clipster-{UUID}"
    probe_cid = clipster_clip(w, f"probe-{len(w.names)}", "instagram", campaign=probe_camp_id)
    camp = db.get_campaign(w.conn, probe_camp_id)
    probe_path = w.rows("SELECT path FROM clips WHERE id=?", (probe_cid,))[0][0]
    acct_id = next((a["id"] for a in w.accounts if a["platform"] == "instagram"), w.accounts[0]["id"])
    probe_pid = w.env.seed.post(acct_id, w.now, platform="instagram", campaign_id=probe_camp_id,
                                key=f"k-probe-{probe_cid}", video_path=probe_path,
                                post_url="https://www.instagram.com/reel/x/", post_id="x")
    dummy_cid = w.rows("SELECT clip_id FROM posts WHERE id=?", (probe_pid,))[0][0]
    w.conn.execute("UPDATE posts SET clip_id=? WHERE id=?", (probe_cid, probe_pid))
    if str(dummy_cid) != str(probe_cid):
        w.conn.execute("DELETE FROM clips WHERE id=?", (dummy_cid,))
    w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (probe_cid,))
    w.conn.commit()
    post_row = dict(w.conn.execute("SELECT * FROM posts WHERE id=?", (probe_pid,)).fetchone())
    submit.submit_clipster(w.conn, w.cfg, campaign=camp, post=post_row)
    w.conn.execute("DELETE FROM posts WHERE id=?", (probe_pid,))
    w.conn.execute("DELETE FROM clips WHERE id=?", (probe_cid,))
    w.conn.commit()
    assert api.asked, "the fake Clipster was never asked"
    api.accounts, api.asked = keep, []


# ================================================================================================================
# CL1
# ================================================================================================================
def test_cl1_the_clip_goes_to_the_linked_account_only(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path)
    read_list(w, api, ["ig2.clips", "someone.else"])
    clips = [clipster_clip(w, f"c{i}") for i in range(3)]
    w.run(72, stages=("post",))
    assert sorted(w.order()) == sorted(clips)
    assert {r["account"] for r in w.site.live} == {"ig2"}


def test_cl1_no_linked_account_no_post_until_a_new_list_names_it(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path)
    read_list(w, api, ["someone.else"])
    clip = clipster_clip(w, "c1")
    w.run(48, stages=("post",))
    assert w.site.attempts == []
    assert w.rows("SELECT status FROM clips WHERE id=?", (clip,)) == [("ready",)], "it waits, it is not thrown away"
    read_list(w, api, ["someone.else", "ig1.clips"])
    w.run(48, stages=("post",))
    assert [r["account"] for r in w.site.live] == ["ig1"]


def test_cl1_only_the_last_list_counts(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path)
    read_list(w, api, ["ig1.clips", "ig2.clips"])
    read_list(w, api, ["ig2.clips"])
    clipster_clip(w, "c1")
    w.block_account("ig2")
    w.run(40, stages=("post",))
    assert w.site.attempts == [], "ig1 was taken off the list, ig2 is stopped"


def test_cl1_nothing_is_held_back_before_the_first_list(make_env, monkeypatch, tmp_path):
    w, _api = start(make_env, monkeypatch, tmp_path)
    clip = clipster_clip(w, "c1")
    w.run(30, stages=("post",))
    assert w.order() == [clip]


@pytest.mark.parametrize("handle", ["", None])
def test_cl1_an_account_without_a_handle_is_not_held_back(make_env, monkeypatch, tmp_path, handle):
    """Ruling of 2026-12-22. The account beside it has a handle that is not listed and stays out."""
    first = account("ig1", "instagram", handle=handle)
    w, api = start(make_env, monkeypatch, tmp_path, accounts=[first, account("ig2", "instagram")])
    read_list(w, api, ["someone.else"])
    clips = [clipster_clip(w, f"c{i}") for i in range(2)]
    w.run(48, stages=("post",))
    assert sorted(w.order()) == sorted(clips) and {r["account"] for r in w.site.live} == {"ig1"}


def test_cl1_only_the_name_is_compared_not_the_platform(make_env, monkeypatch, tmp_path):
    """Ruling of 2026-12-22. Clipster lists the name as an Instagram account; the YouTube account of that name counts."""
    w, api = start(make_env, monkeypatch, tmp_path, accounts=[account("yt1", "youtube", handle="@Our.Clips"),
                                                              account("yt2", "youtube", handle="other.clips")])
    read_list(w, api, ["our.clips"])
    clip = clipster_clip(w, "c1", "youtube")
    w.block_account("yt1")
    w.run(40, stages=("post",))
    assert w.site.attempts == []
    w.run(30, stages=("post",))
    assert [(w.names[r["sha"]], r["account"]) for r in w.site.live] == [(clip, "yt1")]


def test_cl1_other_marketplaces_and_unpaid_clips_do_not_care(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path)
    read_list(w, api, ["someone.else"])
    held = clipster_clip(w, "c1", score=99)
    paid = w.add_paid("p1", score=1)
    w.add_unpaid("u1", "ig1")
    w.add_unpaid("u2", "yt1")
    w.run(72, stages=("post",))
    assert sorted(w.order()) == sorted([paid, "u1", "u2"]) and w.tries(held) == []


@settings(max_examples=60, **SETTINGS)
@given(listed=st.lists(st.sampled_from(["ig1.clips", "ig2.clips", "yt1.clips", "ig1", "ig1.clips2", "other"]), min_size=1,
                       max_size=4, unique=True),
       style=st.lists(st.sampled_from([str, str.upper, str.title, lambda s: "@" + s, lambda s: "@" + s.upper()]), min_size=4,
                      max_size=4),
       own=st.sampled_from(["{}", "@{}", "@{}!"]), source=st.sampled_from(["clipster", "contentrewards"]))
def test_cl1_property_linked_iff_the_handle_is_listed(make_env, monkeypatch, tmp_path_factory, listed, style, own, source):
    d = tmp_path_factory.mktemp("cl1")

    def handle(a):
        h = own.replace("!", "").format(f"{a}.clips")
        return h.upper() if own.endswith("!") else h

    w, api = start(make_env, monkeypatch, d, name=f"h-{d.name}",
                   accounts=[account(a, "instagram", handle=handle(a)) for a in ("ig1", "ig2")])
    read_list(w, api, [f(n) for f, n in zip(style, listed)])
    for i in range(4):
        clipster_clip(w, f"c{i}") if source == "clipster" else w.add_paid(f"p{i}")
    w.run(50, 60, stages=("post",))
    used = {r["account"] for r in w.site.live}
    want = {"ig1", "ig2"} if source != "clipster" else {a for a in ("ig1", "ig2") if f"{a}.clips" in listed}
    assert used == want
    w.conn.close()


# ================================================================================================================
# CL2
# ================================================================================================================
def tries_of(api: Clipster) -> list:
    return list(api.asked)


def assert_paced(asked: list) -> None:
    for a, b in zip(asked, asked[1:]):
        assert b - a >= 30 * MIN, f"asked again after {b - a}"


def assert_within_a_day(asked: list, posted_at) -> None:
    late = [a - posted_at for a in asked if a - posted_at > timedelta(hours=24)]
    assert not late, f"asked again more than 24 hours after posting: {late}"


def run_submit(w: World, minutes: float, step: float = 0.5, each=None) -> None:
    """The bot looks at its posts every 30 seconds."""
    w.run(minutes / 60, step, stages=("submit",), each=each)


def test_cl2_through_a_day_without_a_reconnection_it_asks_every_half_hour(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    clipster_post(w, "A1", "ig1")
    run_submit(w, 23.9 * 60, 1)
    asked = tries_of(api)
    assert_paced(asked)
    assert asked[0] - posted <= 5 * MIN and api.taken == []
    assert max(b - a for a, b in zip(asked, asked[1:])) <= 35 * MIN and asked[-1] - posted >= timedelta(hours=23)


@pytest.mark.parametrize("step", [1, 7, 25])
def test_cl2_it_is_not_asked_again_once_24_hours_have_passed(make_env, monkeypatch, tmp_path, step):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    clipster_post(w, "A1", "ig1")
    run_submit(w, 30 * 60, step)
    assert_within_a_day(tries_of(api), posted)


@pytest.mark.parametrize("back_min", [1, 29, 31, 45, 300, 719, 1200, 23 * 60 + 20])
def test_cl2_the_first_try_after_the_reconnection_submits(make_env, monkeypatch, tmp_path, back_min):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    pid = clipster_post(w, "A1", "ig1")

    def each():
        if w.now - posted >= back_min * MIN:
            api.accounts["ig1.clips"]["connected"] = True

    run_submit(w, back_min + 90, 1, each=each)
    assert len(api.taken) == 1, "submitted once"
    assert api.taken[0][0] - posted <= (back_min + 32) * MIN
    assert_paced(tries_of(api))
    assert w.rows("SELECT status FROM submissions WHERE post_id=?", (pid,)) == [("submitted",)]


def test_cl2_after_24_hours_a_reconnection_comes_too_late(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    posted = w.now
    clipster_post(w, "A1", "ig1")
    run_submit(w, 24 * 60, 1)
    w.clock.set(posted + timedelta(hours=24, minutes=1))
    api.accounts["ig1.clips"]["connected"] = True
    run_submit(w, 24 * 60, 5)
    assert api.taken == [], "submitted although Clipster only takes posts of the last 24 hours"


def test_cl2_a_restart_does_not_forget_the_last_try(make_env, monkeypatch, tmp_path):
    w, api = start(make_env, monkeypatch, tmp_path, linked={"ig1.clips": ("instagram", False)})
    clipster_post(w, "A1", "ig1")
    run_submit(w, 180, 1, each=w.restart)
    assert len(tries_of(api)) >= 5
    assert_paced(tries_of(api))


def submitted_at(w: World, api: Clipster, name: str):
    return next((t for t, url in api.taken if f"/{name}" in url), None)


@pytest.mark.parametrize("gone", [0, 59.5, 60, 60.5, 61, 63, 66])
def test_cl2_other_posts_do_not_wait(make_env, monkeypatch, tmp_path, gone):
    """A YouTube post whose account is fine, made while the Instagram account waits for its owner: right before, in the
    same pass as, and right after a try for the Instagram post. It is handed in at the very pass it would be without it."""
    times = {}
    for kind in ("alone", "beside"):
        linked = {"ig1.clips": ("instagram", False), "yt1.clips": ("youtube", True)}
        w, api = start(make_env, monkeypatch, tmp_path, linked=linked, name=f"home-{kind}")
        begin = w.now
        if kind == "beside":
            clipster_post(w, "A1", "ig1")
        if gone:
            run_submit(w, gone - 0.5)
        clipster_post(w, "B1", "yt1")
        run_submit(w, 45)
        times[kind] = submitted_at(w, api, "B1") - begin
    assert times["beside"] == times["alone"]


def test_cl2_the_half_hour_wait_is_for_clipster_only(make_env, monkeypatch, tmp_path):
    """Vyro takes a post for 30 minutes only. When it asks for the same reconnection, waiting half an hour would lose the
    post: it has to go in soon after the account is back, ten minutes after it went live."""
    import autoclip.submit as submod
    from autoclip import db
    from autoclip.types import Submission

    w = World(make_env, monkeypatch, tmp_path)
    db.kv_set(w.conn, "approval_mode:vyro", "automatic")
    begin = w.now
    paid = w.add_paid("v1", campaign="vyro-1", source="vyro")
    path = w.rows("SELECT path FROM clips WHERE id=?", (paid,))[0][0]
    pid = w.env.seed.post("ig1", w.now, key="k-v1", video_path=path, post_url="https://www.instagram.com/reel/v1/", post_id="v1")

    def vyro(conn, cfg, post_id, campaign_id):
        if w.now - begin < 10 * MIN:
            return Submission(id="", post_id=str(post_id), campaign_id=campaign_id, status="needs_oauth_link",
                              marketplace_ref="vyro: connect the account first")
        return db.insert_submission(conn, post_id=post_id, campaign_id=campaign_id, status="submitted", marketplace_ref="v-1",
                                    submitted_at=w.now.isoformat())

    monkeypatch.setattr(submod, "submit", vyro)
    run_submit(w, 45)
    ((status, at),) = w.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pid,))
    assert status == "submitted" and at <= (begin + 13 * MIN).isoformat()


@pytest.mark.parametrize("fine_first", [True, False])
def test_cl2_two_accounts_of_one_platform_only_one_must_be_reconnected(make_env, monkeypatch, tmp_path, fine_first):
    """ig2 is connected, ig1 is not. The clip of ig2 is submitted; the clip of ig1 waits and is submitted later."""
    names = {"ig1.clips": ("instagram", False), "ig2.clips": ("instagram", True)}
    linked = dict(sorted(names.items(), reverse=fine_first))
    w, api = start(make_env, monkeypatch, tmp_path, linked=linked)
    clipster_post(w, "A1", "ig1")
    clipster_post(w, "B1", "ig2")
    run_submit(w, 120)
    assert submitted_at(w, api, "B1") is not None and submitted_at(w, api, "A1") is None
    api.accounts["ig1.clips"]["connected"] = True
    run_submit(w, 60)
    assert submitted_at(w, api, "A1") is not None, "the clip was given up although its account came back within hours"


@settings(max_examples=25, **SETTINGS)
@given(posts=st.lists(st.tuples(st.sampled_from(["ig1", "yt1"]), st.integers(0, 400)), min_size=1, max_size=3,
                      unique_by=lambda t: t[1]),
       back=st.dictionaries(st.sampled_from(["ig1", "yt1"]), st.integers(1, 26 * 60), max_size=2),
       step=st.sampled_from([1, 3, 7]))
def test_cl2_property_half_an_hour_apart_and_submitted_when_back(make_env, monkeypatch, tmp_path_factory, posts, back, step):
    """Posts at different minutes, accounts that come back at different minutes or never, over 31 hours. (The end of
    the 24 hours has its own tests.)"""
    d = tmp_path_factory.mktemp("cl2")
    w, api = start(make_env, monkeypatch, d, name=f"h-{d.name}",
                   linked={"ig1.clips": ("instagram", False), "yt1.clips": ("youtube", False)})
    begin = w.now
    todo = sorted((m, a, f"V{i}") for i, (a, m) in enumerate(posts))
    made = {name: (a, begin + m * MIN) for m, a, name in todo}
    checks: dict[str, list] = {}

    def each():
        gone = (w.now - begin) / MIN
        while todo and todo[0][0] <= gone:
            m, a, name = todo.pop(0)
            clipster_post(w, name, a, minutes_ago=gone - m)
        for a, m in back.items():
            if gone >= m:
                api.accounts[f"{a}.clips"]["connected"] = True

    import autoclip.submit as submod

    real = submod.submit

    def noted(conn, cfg, post_id, campaign_id):
        (code,) = conn.execute("SELECT post_id FROM posts WHERE id=?", (post_id,)).fetchone()
        checks.setdefault(code, []).append(w.now)
        return real(conn, cfg, post_id, campaign_id)

    with monkeypatch.context() as m:
        m.setattr(submod, "submit", noted)
        each()
        run_submit(w, 31 * 60, step, each=each)
    slack = (step * 2 + 6 * len(posts)) * MIN  # the marketplace is opened for one post at a time
    for name, (a, posted) in made.items():
        assert_paced(checks.get(name, []))
        at = submitted_at(w, api, name)
        returned = begin + back[a] * MIN if a in back else None
        ready = max(returned, posted) if returned else None
        if ready and ready - posted <= timedelta(hours=23) - slack:
            assert at is not None and at - ready <= 30 * MIN + slack, f"{name}: back at {ready}, submitted {at}"
        if at is not None:
            assert ready and ready <= at
    assert len({u for _t, u in api.taken}) == len(api.taken), "a post was submitted twice"
    w.conn.close()
