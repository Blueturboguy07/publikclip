"""DL1/DL2 at the final upload boundary, including pre-DL stored clips."""
from __future__ import annotations

import itertools
import json
import re

import pytest

from conftest import make_campaign
from exactkit import ec, logged
from unpaidkit import World, account

DISCLOSURES = {"#ad", "#advertisement", "#sponsored"}
CHOSEN_LABELS = [
    ((), "#ad"),
    (("#sPoNsOrEd", "#AdVeRtIsEmEnT"), "#sponsored"),
    (("#AdVeRtIsEmEnT", "#sPoNsOrEd"), "#advertisement"),
    (("#sPoNsOrEd", "#aD"), "#ad"),
]
TOPIC = ["#adventure", "#camping", "#outdoors", "#trip", "#forest", "#trail"]
HOOK = "The trail leads out of the forest"


def hashtags(text):
    return [match.casefold() for match in re.findall(r"(?<!\w)#\w+", text)]


def put_attempt(w, cid, platform):
    acct = {"instagram": "ig1", "youtube": "yt1", "tiktok": "tt1"}[platform]
    key = f"{cid}:{acct}"
    w.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?, 'pending')",
        (cid, acct, platform, key),
    )
    w.conn.commit()
    return acct, key


def send(w, cid, platform, text, tags):
    from autoclip.post import post

    acct, key = put_attempt(w, cid, platform)
    path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    return post(w.cfg, platform, acct, path, text, tags, None, key)


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    from autoclip.post import tiktok

    accounts = [account("ig1", "instagram"), account("yt1", "youtube"), account("tt1", "tiktok")]
    w = World(make_env, monkeypatch, tmp_path, accounts)
    monkeypatch.setattr(
        tiktok,
        "upload_video",
        lambda ctx, page, *, video_path, caption, mark_unknown, **_kw: w.site._upload(
            page, video_path, caption, None, mark_unknown
        ),
    )
    yield w
    w.conn.close()


@pytest.mark.parametrize("platform", ["instagram", "youtube", "tiktok"])
@pytest.mark.parametrize("fresh", [False, True], ids=["older-render", "new-caption"])
def test_generated_campaign_matrix(world, platform, fresh):
    from autoclip.clip import build_caption

    for i, ((listed, label), no_extra, inline, size) in enumerate(itertools.product(
        CHOSEN_LABELS, [False, True], ["", " #aD", " #adventure"], [0, 2, 4]
    )):
        required = [f"#Trail{j}" for j in range(size)]
        mentions = ["@TrailTeam", "@ParkCrew"]
        rules = "No extra hashtags." if no_extra else "Use relevant hashtags."
        camp = make_campaign(id=f"trail-{i}", platforms=[platform], required_tags=[*listed, *required],
                             required_mentions=mentions, brief_text=rules)
        cid = world.add_paid(f"matrix-{i}", platform, campaign=camp.id, required_tags=camp.required_tags,
                             required_mentions=mentions, brief_text=rules)
        typed = HOOK + inline + "\n\n" + " ".join(mentions)
        tags = [*required, *TOPIC, "#SPONSORED"]
        expected = None if no_extra and not listed else label
        if fresh:
            out = build_caption(camp, HOOK + inline, TOPIC, platform, "podcasts")
            typed, tags = out["caption"], out["hashtags"]
            labels = [t for t in hashtags(typed) if t in DISCLOSURES]
            assert labels == ([expected] if expected else []), (i, typed)
            if expected:
                assert typed.casefold().startswith(expected + " "), (i, typed)
        result = send(world, cid, platform, typed, tags)
        tried = world.tries(cid)
        if expected is None and platform in ("instagram", "tiktok"):
            assert not tried and "disclosure" in result.error.casefold()
            continue
        assert result.status == "published", (i, result)
        text = tried[0]["text"]
        actual_tags = hashtags(text)
        assert [t for t in actual_tags if t in DISCLOSURES] == ([expected] if expected else []), (i, text)
        if expected:
            assert text.casefold().startswith(expected + " "), (i, text)
        assert set(t.casefold() for t in required) <= set(actual_tags), (i, text)
        assert set(m.casefold() for m in mentions) <= set(re.findall(r"@\w+", text.casefold())), (i, text)
        if no_extra:
            assert set(actual_tags) <= {t.casefold() for t in [*required, *listed]}, (i, text)
        if platform == "instagram":
            assert len(actual_tags) <= 5, (i, text)
        elif platform == "youtube":
            assert tried[0]["title"] == HOOK, (i, tried)


@pytest.mark.parametrize(("platform", "limit"), [("instagram", 2200), ("youtube", 5000)])
@pytest.mark.parametrize("tail_gap", [0, 3, 13])
def test_required_tokens_survive_near_site_limit(world, platform, limit, tail_gap):
    parts = (HOOK + "\n", "\n@TrailTeam\n\n#TrailSeries")
    body = parts[0] + "x" * (limit - tail_gap - len(parts[0]) - len(parts[1])) + parts[1]
    cid = world.add_paid("long", platform, required_tags=["#TrailSeries"], required_mentions=["@TrailTeam"])
    result = send(world, cid, platform, body, ["#TrailSeries"])
    tried = world.tries(cid)
    if tail_gap < 4 and result.status == "failed_safe":
        assert not tried
        assert "ad disclosure:" in (result.error or "").casefold()
    else:
        assert result.status == "published", result.error
        assert len(tried) == 1
        text = tried[0]["text"]
        assert len(text) <= limit
        assert text.startswith("#ad ")
        assert "#trailseries" in hashtags(text)
        assert "@TrailTeam" in text


def test_instagram_trims_topical_tags_from_end(world):
    cid = world.add_paid("order", required_tags=["#TrailSeries"], required_mentions=["@TrailTeam"])
    result = send(world, cid, "instagram", HOOK + " @TrailTeam\n\n#TrailSeries", TOPIC)
    assert result.status == "published", result.error
    assert hashtags(world.tries(cid)[0]["text"]) == ["#ad", "#trailseries", *TOPIC[:3]]


@pytest.mark.parametrize("platform", ["instagram", "youtube", "tiktok"])
@pytest.mark.parametrize("label", ["#Ad", "#adventure"])
def test_exact_pair_reaches_editor_verbatim_or_is_held(world, platform, label):
    cid = world.add_paid("exact", platform, required_tags=["#TrailSeries"], required_mentions=["@TrailTeam"])
    text = f"{HOOK} @TrailTeam.\n\n\n{label}\n#TrailSeries"
    title = "A different title"
    ec().set(world.conn, cid, "  " + text.replace("\n", "\r\n") + "\n ", title)
    result = send(world, cid, platform, text, TOPIC)
    if platform in ("instagram", "tiktok") and label == "#adventure":
        assert not world.tries(cid) and "disclosure" in result.error.casefold()
    else:
        assert result.status == "published", result.error
        assert world.tries(cid)[0]["text"] == text
        if platform == "youtube":
            assert world.tries(cid)[0]["title"] == title


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
@pytest.mark.parametrize("origin", ["warmup", "unpaid"])
def test_outside_paid_campaign_text_is_unchanged(world, platform, origin):
    acct = "ig1" if platform == "instagram" else "yt1"
    from unpaidkit import LICENCE
    text = f"{HOOK}\n{LICENCE}\n\n#camping #adventure"
    if origin == "unpaid":
        cid = world.add_unpaid("unpaid", acct, caption=text, tags=["#camping", "#adventure"]).id
    else:
        cid = world.add_paid("warm", platform, source="warmup", required_tags=[], required_mentions=[])
    result = send(world, cid, platform, text, ["#camping", "#adventure"])
    assert result.status == "published", result.error
    assert world.tries(cid)[0]["text"] == text
    if platform == "youtube":
        assert world.tries(cid)[0]["title"] == HOOK


@pytest.mark.parametrize("hold", ["over Instagram cap", "new mention"])
def test_held_clip_has_no_account_cost_and_next_clip_goes(world, hold):
    from autoclip import db, loop

    tags = ["#TrailSeries"] if hold == "new mention" else ["#one", "#two", "#three", "#four", "#five"]
    cid = world.add_paid("hold", score=99, campaign="held", required_tags=tags, required_mentions=[])
    other = world.add_paid("next", score=80, campaign="other", required_tags=[], required_mentions=[])
    if hold == "new mention":
        ec().set(world.conn, cid, HOOK + "\n\n#Ad #TrailSeries", "A clear title")
        camp = db.get_campaign(world.conn, "held")
        camp.required_mentions = ["@TrailTeam"]
        db.save_campaign(world.conn, camp)
    world.tick(("post",))
    assert not world.tries(cid)
    reason = logged(world)
    assert ("trailteam" if hold == "new mention" else "five hashtag") in reason, reason
    assert not world.rows("SELECT 1 FROM posts WHERE clip_id=? AND posted_at IS NOT NULL", (cid,))
    assert not world.rows("SELECT 1 FROM account_events WHERE account_id='ig1'")
    values = dict(world.rows("SELECT key, value FROM kv"))
    assert not values.get("retry_after:ig1") and not values.get("cooldown:ig1")
    assert int(values.get("consec_fail:ig1", 0)) == 0
    assert int(values.get(f"post_attempts:{cid}:ig1", 0)) == 0
    if not world.tries(other):
        loop.post_stage(world.conn, world.cfg, world.now, account_id="ig1")
    assert world.live(other), reason


def test_status_on_hand_seeded_posts(make_env, capsys):
    from autoclip import cli

    env = make_env([account("ig1", "instagram"), account("yt1", "youtube"), account("tt1", "tiktok")])
    cases = [
        ("youtube", "#aD. First", None, "published", "paid"),
        ("youtube", "First #ADVENTURE #Ads", None, "published", "paid"),
        ("youtube", "First", "confirmed", "published", "paid"),
        ("youtube", "First", "pending", "published", "paid"),
        ("youtube", "#Sponsored", None, "pending", "paid"),
        ("youtube", "#Ad", None, "published", "unpaid"),
        ("instagram", "First\n#AdVeRtIsEmEnT!", None, "published", "paid"),
        ("instagram", "First", "confirmed", "published", "paid"),
        ("instagram", "#Ad", None, "published", "warmup"),
        ("instagram", "#Ad", None, "published", "warmup-row"),
        ("tiktok", "First #Sponsored", None, "published", "paid"),
        ("tiktok", "First", None, "failed_safe", "paid"),
        ("tiktok", "First", None, "published", "paid"),
    ]
    for i, (platform, text, verification, status, kind) in enumerate(cases):
        from autoclip import unpaid
        acct = dict(youtube="yt1", instagram="ig1", tiktok="tt1")[platform]
        campaign = unpaid.CAMPAIGN_ID if kind == "unpaid" else kind
        source = "warmup" if kind == "warmup" else "contentrewards"
        env.conn.execute("INSERT OR IGNORE INTO campaigns(id,source,json) VALUES(?,?,'{}')", (campaign, source))
        env.conn.execute("INSERT INTO clips(id,campaign_id,status) VALUES(?,?,'posted')", (str(i), campaign))
        if kind == "warmup-row":
            env.conn.execute("INSERT INTO warmups(clip_id,account_id,item_key,person,source_url,moment_json,permission_url,permission_quote,why,created_at) VALUES(?,?,'','','','','','','','')", (str(i), acct))
        env.conn.execute(
            "INSERT INTO posts (clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?,?)",
            (str(i), acct, platform, f"hand-{i}", status),
        )
        env.conn.execute("INSERT INTO kv VALUES(?,?)", (f"handed_text:hand-{i}", json.dumps([text, "Title"])))
        if verification:
            env.conn.execute("INSERT INTO kv VALUES(?,?)", (f"adlabel:youtube:hand-{i}", verification))
    env.conn.commit()
    assert cli.main(["adlabel", "status"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "instagram: 1 labelled, 1 not labelled",
        "tiktok: 1 labelled, 1 not labelled",
        "youtube: 2 labelled, 2 not labelled",
    ]
    env.conn.close()
