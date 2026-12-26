"""Gap tests for unpaid clip posting rules (UC1 to UC9) and speaker codes (SC1).

Written from docs/INVARIANTS.md using unpaidkit.World and public compliance checks.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from conftest import make_campaign
from unpaidkit import World, phash_of

FILE = b"one and the same gap video " * 20
PLACES = ["caption", "title", "hook", "card"]


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    return World(make_env, monkeypatch, tmp_path)


def status(w: World, cid: str) -> str:
    return w.rows("SELECT status FROM clips WHERE id=?", (cid,))[0][0]


def shas_live(w: World, platform: str) -> list[str]:
    return [r["sha"] for r in w.site.live if r["platform"] == platform]


def paid_copy(w: World, name: str, platform: str = "instagram", content: bytes = FILE,
              phash: str | None = None) -> tuple[str, Path]:
    """A paid clip whose file has exactly these bytes."""
    cid = w.add_paid(name, platform, phash=phash)
    path = w.dir / f"paid-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + content)
    w.names[hashlib.sha256(path.read_bytes()).hexdigest()] = cid
    return cid, path


def refused(text: str, place: str = "caption") -> list[str]:
    from autoclip import compliance
    from autoclip.types import ClipRecord

    kw = dict(id="x", campaign_id="cr-1", source_sha256="0", path="/nonexistent.mp4", duration_s=24.0,
              caption_text="A calm first line", hashtags=[], title="Knife skills")
    bundle = {"caption": "A calm first line", "title": "Knife skills", "hashtags": []}
    meta: ClipRecord | dict = ClipRecord(**kw)
    if place == "caption":
        bundle["caption"] = f"A calm first line\n\n{text}"
    elif place == "title":
        bundle["title"] = text
    elif place == "hook":
        bundle["caption"] = text
    else:
        meta = {"layers": [{"type": "card", "text": text, "start_s": 3.0, "end_s": 6.0}]}
    out = compliance.check_clip_and_caption_compliance(make_campaign(), meta, bundle, "instagram")
    return [r for r in out if r.startswith("speaker_code:")]


# ---- 1. Paid upload ends as unknown: same-file unpaid clip on same account must not go out -----
@pytest.mark.parametrize("prior_fail", [False, True])
@pytest.mark.parametrize("outcome", ["unknown_dead", "unknown_live"])
def test_paid_unknown_blocks_same_file_unpaid_on_same_account(world, prior_fail, outcome):
    from autoclip import unpaid

    w = world
    w.block_account("ig2")
    w.site.readable = False

    if prior_fail:
        u = w.add_unpaid("u", "ig1", content=FILE, phash="", before_paid=False)
        w.site.script["ig1"] = ["fail"]
        w.tick(("post",))
        assert [a["outcome"] for a in w.site.attempts] == ["fail"]
        assert w.rows("SELECT status FROM posts WHERE clip_id='u'") == [("failed_safe",)]

    paid_id, paid_path = paid_copy(w, "p", "instagram", content=FILE)
    w.site.script["ig1"] = [outcome]
    w.run(2, stages=("post",))
    paid_attempts = [a for a in w.site.attempts if a["path"] == str(paid_path)]
    assert len(paid_attempts) == 1
    assert w.rows("SELECT status FROM posts WHERE clip_id=?", (paid_id,)) == [("unknown",)]

    if not prior_fail:
        u = w.add_unpaid("u", "ig1", content=FILE, phash="", before_paid=False)

    assert unpaid.pick(w.conn, w.cfg.account("ig1"), before_paid=False) is None

    other = w.add_unpaid("other", "ig1", before_paid=False)
    w.run(96, stages=("recheck", "post"))

    assert any(r["path"] == str(other.path) for r in w.site.live), "ig1 should resume posting other clips"
    u_attempts = [a for a in w.site.attempts if a["path"] == str(u.path)]
    if prior_fail:
        assert [a["outcome"] for a in u_attempts] == ["fail"], u_attempts
    else:
        assert u_attempts == [], u_attempts
    assert [r for r in w.site.live if r["path"] == str(u.path)] == []


# ---- 2. Definite failure AFTER the share click does not block retrying the unpaid clip ---------
@pytest.mark.parametrize("acct,platform", [("ig1", "instagram"), ("yt1", "youtube")])
@pytest.mark.parametrize("definite_status", ["failed_safe", "failed"])
def test_unpaid_definite_failure_after_share_click_can_be_retried_and_goes_out_once(
    world, monkeypatch, acct, platform, definite_status
):
    from autoclip.post import browser as B
    from autoclip.post import instagram, youtube

    w = world
    u = w.add_unpaid("u1", acct, phash="")
    seen = {"failed_once": False}

    if platform == "instagram":
        orig = instagram.upload_reel

        def fail_after_share(ctx, page, *, video, caption, mark_unknown, **kw):
            if not seen["failed_once"]:
                seen["failed_once"] = True
                mark_unknown()
                raise B.StepError("definite failure after share click")
            return orig(ctx, page, video=video, caption=caption, mark_unknown=mark_unknown, **kw)

        monkeypatch.setattr(instagram, "upload_reel", fail_after_share)
    else:
        orig = youtube.upload_short

        def fail_after_share(ctx, page, *, video, title, description, mark_unknown, **kw):
            if not seen["failed_once"]:
                seen["failed_once"] = True
                mark_unknown()
                raise B.StepError("definite failure after share click")
            return orig(ctx, page, video=video, title=title, description=description, mark_unknown=mark_unknown, **kw)

        monkeypatch.setattr(youtube, "upload_short", fail_after_share)

    w.tick(("post",))
    assert seen["failed_once"] is True
    assert w.rows("SELECT status FROM posts WHERE clip_id='u1'") == [("failed_safe",)]
    if definite_status != "failed_safe":
        w.conn.execute("UPDATE posts SET status=? WHERE clip_id='u1'", (definite_status,))
        w.conn.commit()
    assert status(w, "u1") == "unpaid"

    w.run(72, stages=("post",))
    assert len(w.live("u1")) == 1, (
        f"expected u1 to be retried and go live once after {definite_status}, "
        f"posts={w.rows('SELECT status, error FROM posts WHERE clip_id=?', ('u1',))}"
    )
    assert [r["path"] for r in w.site.live] == [str(u.path)]
    assert status(w, "u1") == "posted"


# ---- 3. Live unpaid file deleted from disk still blocks a paid clip with the same bytes --------
@pytest.mark.parametrize("acct,platform", [("ig1", "instagram"), ("yt1", "youtube")])
def test_live_unpaid_with_deleted_stored_file_still_blocks_same_bytes_paid_clip(world, acct, platform):
    w = world
    u = w.add_unpaid("u", acct, content=FILE, phash="")
    w.run(30, stages=("post",))
    assert w.order() == ["u"]

    u.path.unlink()
    (w.dir / "in-u.mp4").unlink(missing_ok=True)
    assert not u.path.exists()

    paid_id, paid_path = paid_copy(w, "p", platform=platform, content=FILE, phash=phash_of("distinct-paid"))
    ctrl_id = w.add_paid("ctrl", platform=platform, score=50.0, phash=phash_of("control-paid"))
    w.run(96, stages=("post",))

    assert status(w, ctrl_id) == "posted", f"control paid clip should post on {platform}"
    assert [a for a in w.site.attempts if a["path"] == str(paid_path)] == [], w.site.attempts
    assert status(w, paid_id) != "posted"


# ---- 4. Unpaid file live on Instagram only: same-bytes paid clip still goes out on YouTube -----
@pytest.mark.parametrize("same_phash", [False, True])
def test_unpaid_live_on_instagram_does_not_exclude_same_bytes_paid_clip_on_youtube(world, same_phash):
    w = world
    ph = phash_of("shared-video")
    w.add_unpaid("u", "ig1", content=FILE, phash=ph if same_phash else "")
    w.run(30, stages=("post",))
    assert w.order() == ["u"]
    assert len(shas_live(w, "instagram")) == 1
    assert shas_live(w, "youtube") == []

    paid_id, paid_path = paid_copy(w, "p", platform="youtube", content=FILE, phash=ph)
    w.run(72, stages=("post",))

    assert status(w, paid_id) == "posted", f"expected YouTube paid clip posted, got {status(w, paid_id)!r}"
    yt_live = [r for r in w.site.live if r["platform"] == "youtube" and r["path"] == str(paid_path)]
    assert len(yt_live) == 1


# ---- 5. SC1: seasons and products in the possessive are not voices and are not refused ---------
POSSESSIVE_HARMLESS = [
    "S2's finale was loud.",
    "S9's camera is still good.",
    "S3's cast is back.",
]


@pytest.mark.parametrize("text", POSSESSIVE_HARMLESS)
@pytest.mark.parametrize("place", PLACES)
def test_sc1_seasons_and_products_in_the_possessive_are_not_refused(text, place):
    assert refused(text, place) == [], f"refused possessive season or product in {place}: {text!r}"


# ---- 6. SC1: voices after a capitalised verb with an ordinary subject are refused --------------
CAP_VERB_ORDINARY_SUBJECT = [
    "The Chef Blamed S2 for the burnt pan.",
    "Our Neighbor Called S1 at midnight.",
]


@pytest.mark.parametrize("text", CAP_VERB_ORDINARY_SUBJECT)
@pytest.mark.parametrize("place", PLACES)
def test_sc1_voices_after_capitalised_verb_with_ordinary_subject_are_refused(text, place):
    assert refused(text, place), f"did not refuse voice code in {place}: {text!r}"


# ---- 7. SC1: voices after a pronoun with a capitalised verb without -ed are refused ------------
PRONOUN_CAP_IRREGULAR_VERB = [
    "Nobody Told S1 about it.",
    "Everyone Saw S2 leave.",
    "She Knew S1 was lying.",
]


@pytest.mark.parametrize("text", PRONOUN_CAP_IRREGULAR_VERB)
@pytest.mark.parametrize("place", PLACES)
def test_sc1_voices_after_pronoun_with_capitalised_non_ed_verb_are_refused(text, place):
    assert refused(text, place), f"did not refuse voice code in {place}: {text!r}"
