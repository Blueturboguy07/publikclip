"""Held paid clips cost the account nothing and the posting loop moves on (DL1, DL2, EC3)."""
from __future__ import annotations

import pytest

from exactkit import ec, logged
from unpaidkit import World, account

HOOK = "One sharp turn and the whole race flipped"


@pytest.fixture
def ig_yt_world(make_env, monkeypatch, tmp_path):
    accounts = [account("ig1", "instagram"), account("yt1", "youtube")]
    w = World(make_env, monkeypatch, tmp_path, accounts)
    yield w
    w.conn.close()


def _account_cost_snapshot(w: World, acct_id: str, cid: str) -> dict:
    kv = dict(w.rows("SELECT key, value FROM kv"))
    events = w.rows("SELECT kind, detail FROM account_events WHERE account_id=?", (acct_id,))
    posts = w.rows("SELECT status, posted_at FROM posts WHERE clip_id=? AND account_id=?", (cid, acct_id))
    clip_status = w.rows("SELECT status FROM clips WHERE id=?", (cid,))[0][0]
    return {
        "events": events,
        "retry_after": kv.get(f"retry_after:{acct_id}"),
        "cooldown": kv.get(f"cooldown:{acct_id}"),
        "consec_fail": int(kv.get(f"consec_fail:{acct_id}", 0) or 0),
        "attempts": int(kv.get(f"post_attempts:{cid}:{acct_id}", 0) or 0),
        "posted_rows": [r for r in posts if r[1] is not None or r[0] in ("published", "unknown")],
        "clip_status": clip_status,
    }


@pytest.mark.parametrize(
    ("case_name", "reason_hint"),
    [
        ("ig-six-required-tags", "five hashtag"),
        ("ig-ban-no-listed-disclosure", "disclosure"),
        ("ig-exact-no-disclosure", "disclosure"),
        ("ig-exact-lookalike-only", "disclosure"),
        ("ig-exact-six-hashtags", "five hashtag"),
        ("ig-exact-campaign-added-tag", "northstar"),
        ("ig-exact-campaign-added-mention", "racecrew"),
    ],
)
def test_held_clip_has_readable_reason_zero_account_cost_and_next_clip_posts(ig_yt_world, case_name, reason_hint):
    from autoclip import db

    w = ig_yt_world
    if case_name == "ig-six-required-tags":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#one", "#two", "#three", "#four", "#five"],
            required_mentions=[],
        )
    elif case_name == "ig-ban-no-listed-disclosure":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#TrailRun"],
            required_mentions=[],
            brief_text="No extra hashtags.",
        )
    elif case_name == "ig-exact-no-disclosure":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#TrailRun"],
            required_mentions=[],
        )
        ec().set(w.conn, held_cid, f"{HOOK}\n\n#TrailRun", "Clean title")
    elif case_name == "ig-exact-lookalike-only":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#TrailRun"],
            required_mentions=[],
        )
        ec().set(w.conn, held_cid, f"{HOOK}\n\n#adventure #TrailRun", "Clean title")
    elif case_name == "ig-exact-six-hashtags":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#Ad", "#TrailRun"],
            required_mentions=[],
        )
        ec().set(w.conn, held_cid, f"{HOOK}\n\n#Ad #TrailRun #a #b #c #d", "Clean title")
    elif case_name == "ig-exact-campaign-added-tag":
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#Ad", "#TrailRun"],
            required_mentions=[],
        )
        ec().set(w.conn, held_cid, f"{HOOK}\n\n#Ad #TrailRun", "Clean title")
        camp = db.get_campaign(w.conn, "held-camp")
        camp.required_tags = ["#Ad", "#TrailRun", "#NorthStar"]
        db.save_campaign(w.conn, camp)
    else:
        held_cid = w.add_paid(
            "held",
            "instagram",
            score=99,
            campaign="held-camp",
            required_tags=["#Ad", "#TrailRun"],
            required_mentions=[],
        )
        ec().set(w.conn, held_cid, f"{HOOK}\n\n#Ad #TrailRun", "Clean title")
        camp = db.get_campaign(w.conn, "held-camp")
        camp.required_mentions = ["@RaceCrew"]
        db.save_campaign(w.conn, camp)

    next_cid = w.add_paid(
        "next-ok",
        "instagram",
        score=70,
        campaign="good-camp",
        required_tags=["#GoodTag"],
        required_mentions=[],
    )

    w.tick(("post",))

    assert not w.tries(held_cid), f"held clip was unexpectedly handed to the site: {w.tries(held_cid)}"
    reason_log = logged(w).casefold()
    assert reason_hint in reason_log, f"missing human-readable reason {reason_hint!r} in logs:\n{reason_log[-1200:]}"

    snap = _account_cost_snapshot(w, "ig1", held_cid)
    assert snap["events"] == []
    assert snap["retry_after"] is None
    assert snap["cooldown"] is None
    assert snap["consec_fail"] == 0
    assert snap["attempts"] == 0
    assert snap["posted_rows"] == []
    assert snap["clip_status"] == "ready"

    # The loop did not stall on the held clip: the next eligible clip posted right away.
    assert w.live(next_cid), f"next eligible clip did not post after held clip; log:\n{reason_log[-1200:]}"


def test_late_disclosure_refusal_in_do_post_never_charges_tries_or_cooldown(ig_yt_world):
    """Even if a clip reaches _do_post directly and post() refuses it for disclosure, tries/strikes/waits stay zero."""
    from autoclip import db, loop

    w = ig_yt_world
    held_cid = w.add_paid(
        "late-held",
        "instagram",
        score=99,
        campaign="late-camp",
        required_tags=["#one", "#two", "#three", "#four", "#five"],
        required_mentions=[],
    )
    next_cid = w.add_paid(
        "late-next",
        "instagram",
        score=50,
        campaign="other-camp",
        required_tags=["#GoodTag"],
        required_mentions=[],
    )
    acct = w.cfg.account("ig1")
    clip = db.get_clip(w.conn, held_cid)

    # Call _do_post five times (past both the 3-failure cooldown and MAX_FAILS) to verify zero strike/retry burn.
    for _ in range(5):
        out = loop._do_post(
            w.conn,
            w.cfg,
            acct,
            clip,
            f"{HOOK}\n\n#one #two #three #four #five",
            ["#one", "#two", "#three", "#four", "#five"],
            w.now,
            exact=None,
        )
        assert out["status"] == "failed_safe"
        assert "ad disclosure:" in logged(w).casefold()

    assert not w.tries(held_cid)
    snap = _account_cost_snapshot(w, "ig1", held_cid)
    assert snap["events"] == []
    assert snap["retry_after"] is None
    assert snap["cooldown"] is None
    assert snap["consec_fail"] == 0
    assert snap["attempts"] == 0
    assert snap["posted_rows"] == []
    assert snap["clip_status"] == "ready"

    # Immediately afterwards, with zero clock advance, the account posts the next eligible clip.
    actions = loop.post_stage(w.conn, w.cfg, w.now, account_id="ig1")
    assert w.live(next_cid), f"account was blocked after late disclosure holds: {actions}"


def test_youtube_exact_caption_without_disclosure_is_not_held_and_uses_switch(ig_yt_world, monkeypatch):
    """Under DL2, YouTube exact paid text without a disclosure hashtag posts verbatim using the paid promotion switch."""
    from autoclip import db, loop
    from autoclip.post import youtube
    from autoclip.post.browser import Outcome

    w = ig_yt_world
    cid = w.add_paid(
        "yt-exact-switch",
        "youtube",
        score=95,
        campaign="yt-camp",
        required_tags=["#TrailRun"],
        required_mentions=[],
    )
    text = f"{HOOK}\n\n#TrailRun"
    title = "Exact title without tag"
    ec().set(w.conn, cid, text, title)

    seen: list[dict] = []

    def fake_upload_short(_ctx, _page, *, title, description, paid_promotion=None, **_kw):
        called = []
        if paid_promotion is not None:
            paid_promotion(True)
            called.append(True)
        seen.append({"title": title, "description": description, "requested_switch": paid_promotion is not None, "called": called})
        return Outcome(post_url="https://www.youtube.com/shorts/abcdefghijk", post_id="abcdefghijk", notes=[])

    monkeypatch.setattr(youtube, "upload_short", fake_upload_short)
    monkeypatch.setattr(youtube, "check_short", lambda *_a, **_k: True)
    from autoclip.post import browser as B
    from contextlib import contextmanager

    @contextmanager
    def fake_open(*_a, **_k):
        yield object(), object()

    monkeypatch.setattr(B, "open_profile", fake_open)

    actions = loop.post_stage(w.conn, w.cfg, w.now, account_id="yt1")
    assert len(seen) == 1, actions
    assert seen[0]["description"] == text
    assert seen[0]["title"] == title
    assert seen[0]["requested_switch"] is True
    assert db.kv_get(w.conn, f"adlabel:youtube:{cid}:yt1") == "confirmed"
