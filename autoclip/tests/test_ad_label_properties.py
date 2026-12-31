"""Property-based DL1/DL2 tests across generated campaigns at the posting boundary."""
from __future__ import annotations

import itertools
import re
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from conftest import make_campaign
from exactkit import ec
from unpaidkit import World, account

SEED = 20261227
DISCLOSURES = frozenset({"#ad", "#advertisement", "#sponsored"})
ODD_DISCLOSURES = ["#aD", "#AD", "#Ad", "#SpOnSoReD", "#SPONSORED", "#AdVeRtIsEmEnT", "#advertisement"]
REQUIRED_POOL = ["#AlphaRun", "#BetaClip", "#GammaDrop", "#DeltaPlay"]
MENTION_POOL = ["@StudioOne", "@CreatorTwo"]
TOPICAL_POOL = ["#adventure", "#outdoors", "#camping", "#forest", "#trail", "#hiking"]
BAN_PHRASES = [
    "",
    "No extra hashtags.",
    "Only use the required hashtags.",
    "Do not add extra hashtags.",
]
HOOK_POOL = [
    "The trail leads straight over the ridge",
    "Nobody expected the engine to hold up",
    "Two seconds left on the climb",
]
EXTRA_INLINE = ["", " #aD", " #Sponsored", " #adventure", " #ads"]

SETTINGS = dict(
    deadline=None,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
    ],
)


def whole_hashtags(text: str) -> list[str]:
    return [m.group(0).casefold() for m in re.finditer(r"(?<![\w&/#])#\w+", text)]


def whole_mentions(text: str) -> set[str]:
    return {m.group(0).casefold() for m in re.finditer(r"(?<![\w/])@\w+", text)}


def expected_disclosure(listed_required: list[str], forbids_extra: bool) -> str | None:
    listed = [t.casefold() for t in listed_required if t.casefold() in DISCLOSURES]
    if "#ad" in listed:
        return "#ad"
    if listed:
        return listed[0]
    return None if forbids_extra else "#ad"


@pytest.fixture
def world_factory(make_env, monkeypatch):
    root = tempfile.TemporaryDirectory(prefix="adl-prop-")
    opened: list[World] = []
    seq = itertools.count()

    def make() -> World:
        for old in opened:
            old.conn.close()
        opened.clear()
        n = next(seq)
        d = Path(root.name) / str(n)
        d.mkdir()
        from autoclip.post import tiktok

        w = World(
            make_env,
            monkeypatch,
            d,
            [account("ig1", "instagram"), account("yt1", "youtube"), account("tt1", "tiktok")],
            name=f"home-{n}",
        )
        monkeypatch.setattr(
            tiktok,
            "upload_video",
            lambda ctx, page, *, video_path, caption, mark_unknown, **_kw: w.site._upload(
                page, video_path, caption, None, mark_unknown
            ),
        )
        opened.append(w)
        return w

    yield make
    for old in opened:
        old.conn.close()
    root.cleanup()


def _send(w: World, cid: str, platform: str, text: str, tags: list[str]):
    from autoclip.post import post

    acct = {"instagram": "ig1", "youtube": "yt1", "tiktok": "tt1"}[platform]
    key = f"{cid}:{acct}"
    w.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?, 'pending')",
        (cid, acct, platform, key),
    )
    w.conn.commit()
    path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    return post(w.cfg, platform, acct, path, text, tags, None, key)


@seed(SEED)
@settings(max_examples=60, **SETTINGS)
@given(
    platform=st.sampled_from(["instagram", "youtube", "tiktok"]),
    fresh=st.booleans(),
    disclosures=st.lists(st.sampled_from(ODD_DISCLOSURES), max_size=3, unique_by=str.casefold),
    req_tags=st.lists(st.sampled_from(REQUIRED_POOL), max_size=4, unique_by=str.casefold),
    req_mentions=st.lists(st.sampled_from(MENTION_POOL), max_size=2, unique_by=str.casefold),
    ban_phrase=st.sampled_from(BAN_PHRASES),
    hook=st.sampled_from(HOOK_POOL),
    inline=st.sampled_from(EXTRA_INLINE),
    topical=st.lists(st.sampled_from(TOPICAL_POOL), min_size=1, max_size=6, unique_by=str.casefold),
)
def test_dl1_generated_paid_properties_at_post_boundary(
    world_factory, platform, fresh, disclosures, req_tags, req_mentions, ban_phrase, hook, inline, topical
):
    from autoclip.clip import build_caption

    w = world_factory()
    required = [*disclosures, *req_tags]
    forbids_extra = bool(ban_phrase)
    want_label = expected_disclosure(required, forbids_extra)

    camp = make_campaign(
        id="prop-camp",
        platforms=[platform],
        required_tags=required,
        required_mentions=req_mentions,
        brief_text=ban_phrase or "Clip the best moments.",
    )
    cid = w.add_paid(
        "prop-clip",
        platform,
        campaign=camp.id,
        required_tags=required,
        required_mentions=req_mentions,
        brief_text=camp.brief_text,
    )

    if fresh:
        built = build_caption(camp, hook + inline, topical, platform, "podcasts")
        cap_in, tags_in = built["caption"], built["hashtags"]
        assert not (set(whole_hashtags(built["title"])) & DISCLOSURES), built["title"]
    else:
        # Simulate a clip rendered before DL1: hook may contain #aD or #adventure, tags may hold extra/disclosure tags.
        mention_line = ("\n\n" + " ".join(req_mentions)) if req_mentions else ""
        cap_in = f"{hook}{inline}{mention_line}"
        tags_in = [*req_tags, *topical, "#SPONSORED"]

    res = _send(w, cid, platform, cap_in, tags_in)
    tries = w.tries(cid)

    needed_total = len({t.casefold() for t in req_tags}) + (1 if want_label else 0)
    if (platform == "instagram" and (want_label is None or needed_total > 5)) or (
        platform == "tiktok" and want_label is None
    ):
        assert not tries
        assert res.status == "failed_safe"
        assert "ad disclosure:" in (res.error or "").casefold()
        return

    assert res.status == "published", (res.error, platform, fresh, required, ban_phrase, cap_in)
    assert len(tries) == 1
    handed = tries[0]["text"]
    found_tags = whole_hashtags(handed)
    found_disclosures = [t for t in found_tags if t in DISCLOSURES]

    if want_label is not None:
        assert found_disclosures == [want_label], handed
        first_line = handed.splitlines()[0]
        assert first_line.casefold().startswith(want_label + " ") or first_line.casefold() == want_label, handed
    else:
        assert found_disclosures == [], handed

    assert {t.casefold() for t in req_tags} <= set(found_tags), handed
    assert {m.casefold() for m in req_mentions} <= whole_mentions(handed), handed

    if forbids_extra:
        allowed = {t.casefold() for t in req_tags} | ({want_label} if want_label else set())
        assert set(found_tags) <= allowed, handed

    if platform == "instagram":
        assert len(found_tags) <= 5, handed
        assert len(handed) <= 2200
    elif platform == "youtube":
        assert len(handed) <= 5000
        title = tries[0]["title"]
        assert not (set(whole_hashtags(title)) & DISCLOSURES), title


@seed(SEED)
@settings(max_examples=30, **SETTINGS)
@given(
    platform=st.sampled_from(["instagram", "youtube"]),
    kind=st.sampled_from(["warmup", "unpaid"]),
    hook=st.sampled_from(HOOK_POOL),
    topical=st.lists(st.sampled_from(["#adventure", "#camping", "#outdoors", "#forest"]), min_size=1, max_size=4, unique=True),
)
def test_non_paid_clips_never_get_disclosure_added(world_factory, platform, kind, hook, topical):
    w = world_factory()
    acct = "ig1" if platform == "instagram" else "yt1"
    from unpaidkit import LICENCE
    body = f"{hook}\n{LICENCE}\n\n" + " ".join(topical)
    if kind == "unpaid":
        cid = w.add_unpaid("unpaid-p", acct, caption=body, tags=topical).id
    else:
        cid = w.add_paid("warm-p", platform, source="warmup", required_tags=[], required_mentions=[])

    res = _send(w, cid, platform, body, topical)
    assert res.status == "published", res.error
    handed = w.tries(cid)[0]["text"]
    assert handed == body
    assert not (set(whole_hashtags(handed)) & DISCLOSURES)


@seed(SEED)
@settings(max_examples=30, **SETTINGS)
@given(
    platform=st.sampled_from(["instagram", "youtube", "tiktok"]),
    include_label=st.booleans(),
    hook=st.sampled_from(HOOK_POOL),
    extra_tags=st.lists(st.sampled_from(["#adventure", "#camping", "#outdoors", "#trail"]), max_size=3, unique=True),
)
def test_dl2_exact_captions_sent_verbatim_or_held(world_factory, platform, include_label, hook, extra_tags):
    w = world_factory()
    cid = w.add_paid(
        "exact-p",
        platform,
        campaign="exact-camp",
        required_tags=["#AlphaRun"],
        required_mentions=["@StudioOne"],
    )
    tag_line = " ".join(([ "#Ad"] if include_label else []) + ["#AlphaRun", *extra_tags])
    exact_text = f"{hook} @StudioOne\n\n\n{tag_line}"
    exact_title = "Hand written exact title"
    ec().set(w.conn, cid, "  " + exact_text.replace("\n", "\r\n") + "\n ", exact_title)

    res = _send(w, cid, platform, exact_text, ["#ignored"])
    tries = w.tries(cid)
    if platform in ("instagram", "tiktok") and not include_label:
        assert not tries and res.status == "failed_safe"
        assert "ad disclosure:" in (res.error or "").casefold()
    else:
        assert res.status == "published", res.error
        assert tries[0]["text"] == exact_text
        if platform == "youtube":
            assert tries[0]["title"] == exact_title
