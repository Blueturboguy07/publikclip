"""Further tests for the fixes of the unpaid rules (UC1, UC4, UC8, UC9) and SC1: a refused clip steps aside and the
owner is told once, one file goes out once, a power cut loses nothing, voice codes in longer text, captions as stored.

Written from docs/INVARIANTS.md and the promises of the fixes. The world is unpaidkit.World.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from unpaidkit import CARD, HOOK_LAYER, LICENCE, Crash, World, flip, phash_of, posted_as_stored

SETTINGS = dict(deadline=None, derandomize=False, database=None,
                suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    return World(make_env, monkeypatch, tmp_path)


def notices(w: World, cid: str) -> list[str]:
    p = w.cfg.logs_dir / "needs-you.md"
    if not p.exists():
        return []
    return [ln for ln in p.read_text(encoding="utf-8").splitlines() if f"unpaid clip {cid} " in ln]


def status(w: World, cid: str) -> str:
    return w.rows("SELECT status FROM clips WHERE id=?", (cid,))[0][0]


def make_refused(w: World, cid: str, acct: str, why: str, **kw) -> None:
    if why == "no layer":
        w.add_unpaid(cid, acct, layers=[HOOK_LAYER], **kw)
    elif why == "voice code":
        w.add_unpaid(cid, acct, layers=[HOOK_LAYER, {**CARD, "text": "S1 says the oven was off."}], **kw)
    elif why == "file missing":
        w.add_unpaid(cid, acct, **kw).path.unlink()
    elif why == "file changed":
        w.add_unpaid(cid, acct, **kw).path.write_bytes(b"something else")
    else:
        raise AssertionError(why)


# ---- a refused clip steps aside ----------------------------------------------------------------
@pytest.mark.parametrize("before_paid", [True, False])
def test_several_refused_clips_in_a_row_step_aside_and_each_is_told_once(world, before_paid):
    w = world
    bad = ["no layer", "voice code", "file missing", "file changed"]
    for i, why in enumerate(bad):
        make_refused(w, f"bad{i}", "ig1", why, before_paid=before_paid)
    w.add_unpaid("good", "ig1", before_paid=before_paid)
    w.run(72, stages=("post",))
    assert w.order() == ["good"]
    for i, why in enumerate(bad):
        assert len(notices(w, f"bad{i}")) == 1, f"{why}: {notices(w, f'bad{i}')}"
        assert status(w, f"bad{i}") == "unpaid", f"{why}: a refused unpaid clip stays stored"
    assert notices(w, "good") == []


@pytest.mark.parametrize("before_paid", [True, False])
def test_refused_clips_do_not_change_what_paid_clips_go_out(make_env, monkeypatch, tmp_path, before_paid):
    seen = []
    for kind in ("without", "with"):
        w = World(make_env, monkeypatch, tmp_path, name=f"h-{kind}")
        if kind == "with":
            for i, why in enumerate(["no layer", "voice code", "file missing"]):
                make_refused(w, f"bad{i}", "ig1", why, before_paid=before_paid)
        paid = [w.add_paid(f"p{i}", score=90 - i) for i in range(3)]
        w.run(72, stages=("post",))
        assert sorted(w.order()) == sorted(paid)
        seen.append([(r["account"], w.names[r["sha"]].split("-")[-1], r["at"] - w.clock.now()) for r in w.site.live])
    assert [a for a, *_ in seen[0]] == [a for a, *_ in seen[1]]
    assert [t for *_, t in seen[0]] == [t for *_, t in seen[1]]


def test_a_new_reason_is_told_and_an_old_reason_is_not_told_again(world):
    """Once per clip and reason: file missing, then changed, then missing again is two notices."""
    w = world
    made = w.add_unpaid("u1", "ig1")
    good = made.path.read_bytes()
    for content in (None, b"other", None, b"other", None):
        if content is None:
            made.path.unlink(missing_ok=True)
        else:
            made.path.write_bytes(content)
        w.run(20, stages=("post",))
    assert w.site.attempts == []
    lines = notices(w, "u1")
    assert len(lines) == 2, "\n".join(lines)
    made.path.write_bytes(good)
    w.run(30, stages=("post",))
    assert w.order() == ["u1"]


def test_a_second_reason_is_told(world):
    w = world
    made = w.add_unpaid("u1", "ig1")
    made.path.write_bytes(b"other")
    w.run(20, stages=("post",))
    assert len(notices(w, "u1")) == 1
    made.path.unlink()
    w.run(20, stages=("post",))
    assert len(notices(w, "u1")) == 2


@pytest.mark.parametrize("before_paid", [True, False])
def test_a_read_only_look_tells_nothing_and_changes_nothing(world, before_paid):
    from autoclip import loop

    w = world
    make_refused(w, "bad", "ig1", "no layer", before_paid=before_paid)
    w.add_unpaid("good", "ig1", before_paid=before_paid)
    before = list(w.conn.iterdump())
    plan = loop.plan_posts(w.conn, w.cfg, w.now)
    assert next(r for r in plan if r["account"] == "ig1")["clip"] == "good"
    assert list(w.conn.iterdump()) == before
    assert notices(w, "bad") == []
    out = loop.post_stage(w.conn, w.cfg, w.now, account_id="ig1", dry_run=True)
    assert out[0]["clip"] == "good" and w.site.attempts == []
    assert w.rows("SELECT COUNT(*) FROM kv WHERE key LIKE 'unpaid_refused:%'")[0][0] == 0
    assert notices(w, "bad") == []


# ---- the same file never goes out twice on one platform ----------------------------------------
FILE = b"one and the same video " * 20


def shas_live(w: World, platform: str) -> list[str]:
    return [r["sha"] for r in w.site.live if r["platform"] == platform]


def paid_copy(w: World, name: str, platform: str = "instagram", content: bytes = FILE, phash: str | None = None) -> str:
    """A paid clip whose file has exactly these bytes."""
    cid = w.add_paid(name, platform, phash=phash)
    path = w.dir / f"paid-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + content)
    import hashlib

    w.names[hashlib.sha256(path.read_bytes()).hexdigest()] = cid
    return cid


@pytest.mark.parametrize("phash", ["", None])
@pytest.mark.parametrize("second", ["ig1", "ig2"])
def test_one_file_under_two_unpaid_ids_goes_out_once(world, second, phash):
    w = world
    w.add_unpaid("a", "ig1", content=FILE, phash="" if phash == "" else phash_of("a"))
    w.add_unpaid("b", second, content=FILE, phash="" if phash == "" else phash_of("b"))
    w.run(96, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1, w.order()


@pytest.mark.parametrize("second", ["ig1", "ig2"])
def test_a_file_posted_as_paid_does_not_go_out_again_as_unpaid(world, second):
    w = world
    paid_copy(w, "p", content=FILE)
    w.run(30, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1
    w.add_unpaid("u", second, content=FILE, phash="")
    w.run(96, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1, w.order()


@pytest.mark.parametrize("second", ["ig1", "ig2"])
def test_a_file_posted_as_unpaid_does_not_go_out_again_as_paid(world, second):
    w = world
    w.add_unpaid("u", "ig1", content=FILE, phash="")
    w.run(30, stages=("post",))
    assert w.order() == ["u"]
    if second == "ig2":
        w.block_account("ig1", kind="challenge")
    else:
        w.block_account("ig2", kind="challenge")
    paid_copy(w, "p", content=FILE)
    w.run(96, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1, [(w.names[r["sha"]], r["account"]) for r in w.site.live]


def test_a_failed_first_try_does_not_open_the_door_to_a_second_copy(world):
    """u fails before the share click, the same file then goes out as a paid clip of the same account: u must not."""
    w = world
    w.block_account("ig2")
    w.add_unpaid("u", "ig1", content=FILE, phash="", before_paid=True)
    w.site.script["ig1"] = ["fail"]
    w.tick(("post",))
    assert [a["outcome"] for a in w.site.attempts] == ["fail"]
    paid_copy(w, "p", content=FILE)
    # the paid clip takes the slot while the file of u is away for a while
    stored = w.unpaid["u"].path
    data = stored.read_bytes()
    stored.unlink()
    w.run(30, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1
    stored.write_bytes(data)
    w.run(72, stages=("post",))
    assert len(shas_live(w, "instagram")) == 1, w.order()


def test_the_same_file_may_go_out_on_both_platforms(world):
    w = world
    w.add_unpaid("a", "ig1", content=FILE, phash="")
    w.add_unpaid("b", "yt1", content=FILE, phash="")
    w.run(72, stages=("post",))
    assert sorted(r["platform"] for r in w.site.live) == ["instagram", "youtube"]


@pytest.mark.parametrize("phash", ["", None])
@pytest.mark.parametrize("fails", [1, 2])
def test_a_try_that_failed_before_the_share_click_is_tried_again(world, fails, phash):
    w = world
    w.add_unpaid("u", "ig1", phash="" if phash == "" else phash_of("u"))
    w.site.script["ig1"] = ["fail"] * fails
    w.run(72, stages=("post",))
    assert [a["outcome"] for a in w.tries("u")] == ["fail"] * fails + ["ok"]


@pytest.mark.parametrize("outcome", ["unknown_live", "unknown_dead", "crash_after"])
def test_after_a_share_click_the_same_file_under_another_id_stays_in(world, outcome):
    w = world
    w.add_unpaid("a", "ig1", content=FILE, phash="")
    w.site.script["ig1"] = [outcome]
    w.run(2, stages=("post",))
    w.add_unpaid("b", "ig2", content=FILE, phash="")
    w.add_unpaid("c", "ig1", content=FILE, phash="")
    w.recover()
    w.run(96, stages=("recheck", "post"))
    assert [w.names[a["sha"]] for a in w.site.attempts] and len(w.site.attempts) == 1, w.site.attempts


# ---- a power cut before the share click --------------------------------------------------------
@pytest.mark.parametrize("before_paid", [True, False])
@pytest.mark.parametrize("cuts", [1, 2])
def test_a_power_cut_before_the_share_click_never_loses_the_clip(world, cuts, before_paid):
    from autoclip import compliance

    w = world
    w.add_unpaid("u", "ig1", before_paid=before_paid)
    w.site.script["ig1"] = ["crash_before"] * cuts

    def each():
        w.recover()
        compliance.quarantine_noncompliant_ready_clips(w.conn, w.cfg)

    w.run(96, stages=("recheck", "post"), each=each)
    assert [a["outcome"] for a in w.tries("u")] == ["crash_before"] * cuts + ["ok"], status(w, "u")


def test_recovery_puts_paid_clips_back_to_ready_and_unpaid_to_unpaid(world):
    w = world
    paid = w.add_paid("p")
    w.site.script["ig1"] = ["crash_before"]
    w.block_account("ig2")
    w.run(3, stages=("post",))
    assert status(w, paid) == "posting"
    w.clock.advance(timedelta(minutes=31))
    w.recover()
    assert status(w, paid) == "ready"
    w.run(48, stages=("post",))
    assert len(w.live(paid)) == 1


def test_the_quarantine_leaves_unpaid_clips_but_still_takes_bad_paid_ones(world):
    from autoclip import compliance

    w = world
    w.add_unpaid("u", "ig1")
    w.conn.execute("UPDATE clips SET status='ready' WHERE id='u'")
    bad = w.add_paid("p", hook="S1 says the oven was never on")
    w.conn.commit()
    compliance.quarantine_noncompliant_ready_clips(w.conn, w.cfg)
    assert status(w, "u") == "ready" and status(w, bad) == "excluded"


# ---- UC1: as stored or not at all --------------------------------------------------------------
PIECES = ["Slow is smooth", " <https://example.org/a>", " 2 > 1", " a<b", "  ", "\r\n", "\n\n", " &amp;", " **bold**", " 🔪",
          " and", "...", " #RaeHolt", " #reels", " @opentable", " " + "very long " * 260, " " + "x" * 3000, "\t", " said:"]


@seed(20261222)
@settings(max_examples=60, **SETTINGS)
@given(parts=st.lists(st.sampled_from(PIECES), min_size=0, max_size=5), acct=st.sampled_from(["ig1", "yt1"]),
       tags=st.lists(st.sampled_from(["#cooking", "#reels", "#Cooking", "#kitchen"]), max_size=3))
def test_uc1_property_the_caption_goes_out_as_stored_or_not_at_all(make_env, monkeypatch, tmp_path_factory, parts, acct, tags):
    d = tmp_path_factory.mktemp("uc1")
    w = World(make_env, monkeypatch, d, name=f"h-{d.name}")
    made = w.add_unpaid("u", acct, caption="Watch the first cut" + "".join(parts) + "\n" + LICENCE, tags=tags)
    w.run(30, stages=("post",))
    for rec in w.site.attempts:
        assert posted_as_stored(made, rec) is None, posted_as_stored(made, rec)
    if not w.site.attempts:
        assert len(notices(w, "u")) == 1
    w.conn.close()


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
def test_uc1_a_plain_caption_does_go_out(world, acct):
    w = world
    made = w.add_unpaid("u", acct)
    w.run(30, stages=("post",))
    assert len(w.site.live) == 1 and posted_as_stored(made, w.site.live[0]) is None
