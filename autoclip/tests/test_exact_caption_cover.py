"""EC6 (docs/INVARIANTS.md): no cover when the brief of a paid clip's campaign forbids one.

Measured on the `cover` the two upload drivers receive. The only extra fake is the ffmpeg run that would cut the frame:
it writes a small file, so the bot's own cover step produces a real file without ffmpeg. Whether a sentence forbids
follows from the rule (its own cases) or from how the sentence was built, never from the code.
"""
from __future__ import annotations

import itertools
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from exactkit import (PLATFORMS, camp_of, change_campaign, ec, has_tag, make_world, paid, post_until_tried)

SEED = 20261223
JPEG = b"\xff\xd8\xff\xe0cover-frame\xff\xd9"
BRIEF = "Clip the best DMZ gameplay moments."
NAME = "Call of Duty Modern Warfare 4"
PAGE_URL = "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit"
PAGE_PADDING = ("Clips must show real gameplay from the game. Keep every clip between twenty and forty seconds. "
                "Post in good quality and keep the sound of the game audible. ") * 4
RULE_CASE = "No reel covers on Instagram or thumbnails"
PLACES = ("brief", "title", "linked page", "member page")

# Every negation and every target the rule lists, each at least once.
FORBIDDING = (
    RULE_CASE + ".",
    "Do not use a cover.",
    "Do not add reel covers.",
    "Never set a thumbnail.",
    "Don't add cover images.",
    "Post without a reel cover.",
    "Avoid thumbnails.",
    "Thumbnails are prohibited.",
    "Cover images are not allowed.",
    "Reel covers are forbidden.",
    "NO THUMBNAILS.",
    "no Cover Image please.",
    "No custom thumbnails.",                                      # R9: bans on a cover the maker adds
    "No custom covers.",
    "No added cover image.",
    "Don\u2019t add cover images.",                                 # R9: a curly apostrophe
    "Caption rules:\nNo thumbnails\nKeep the game sound",           # R9: a line break ends a sentence
    "Thumbnails/covers: NO",                                        # R12
    "Custom covers = not allowed",
    "Thumbnails are a no",
    "No edited covers",
    "Do you want views? Thumbnails are not allowed.",              # a question mark ends a sentence
    "No idea what to pick? Post without a thumbnail.",
)
HARMLESS = (
    "Use a clear thumbnail.",
    "Make sure the cover is readable.",
    "No misleading thumbnails.",
    "Covers of songs are not allowed.",
    "No cover songs.",
    "Don't forget the thumbnail.",
    "Do not add background music. Use a clear thumbnail.",
    "Never reuse footage you did not record. The cover should show the squad.",
    "Never discover the ending in the first second.",
    "Don\u2019t forget the thumbnail.",
    "Do not add background music\nUse a clear thumbnail",           # R9: two sentences, the ban is in the first
    "Never reuse footage\nThe cover should show the squad",
    "Reposts: never\nThumbnail: a clear frame of the squad",         # R9: the "never" belongs to the first line
    "Background music: no\nCover: the extraction shot",
    "No misleading captions or thumbnails.",                        # R9: a kind of content is banned, not the cover
    "No thumbnail? No pay.",                                        # R12
    "If you do not add a cover your post is rejected",
    "Not adding a thumbnail will get you rejected",
    "There is no excuse for not adding a thumbnail",
    "Never ever cover the watermark",
    "Do not ever cover the logo",
)


def fake_ffmpeg(monkeypatch) -> None:
    from autoclip.post import cover as covermod

    def run(argv: list[str]) -> int:
        Path(argv[-1]).write_bytes(JPEG)
        return 0

    monkeypatch.setattr(covermod, "_default_run", run)


def watch_covers(w, monkeypatch) -> list[dict]:
    """What the two upload drivers are handed as cover file, one entry per upload, in order."""
    from autoclip.post import instagram, youtube

    got: list[dict] = []

    def wrap(real, platform):
        def upload(ctx, page, **kw):
            assert "cover" in kw, "the upload driver was not told about a cover at all"
            cover = kw["cover"]
            got.append(dict(platform=platform, sha_video=Path(kw["video"]).read_bytes(), cover=cover,
                            content=None if cover is None else Path(cover).read_bytes()))
            return real(ctx, page, **kw)

        return upload

    monkeypatch.setattr(instagram, "upload_reel", wrap(w.site.upload_reel, "instagram"))
    monkeypatch.setattr(youtube, "upload_short", wrap(w.site.upload_short, "youtube"))
    return got


def clip_of(w, platform, sentence: str | None, place: str = "brief", name: str = "clip", campaign: str | None = None) -> str:
    """A ready paid clip whose campaign carries `sentence` in one place of its rule text and nowhere else."""
    brief, title = BRIEF, NAME
    if place == "brief" and sentence:
        brief = f"{BRIEF} {sentence}"
    if place == "title" and sentence:
        title = f"{NAME}. {sentence}"
    if place == "linked page":
        brief = f"{BRIEF} Full rules: {PAGE_URL}"
    cid = paid(w, name, platform, tags=["#Ad"], title=title, brief_text=brief, campaign=campaign)
    if place == "linked page":
        from autoclip import rulelinks

        body = PAGE_PADDING + (sentence or "")
        rulelinks.refresh(w.conn, camp_of(w, cid), w.now, get=lambda _url: (200, body))
        assert not rulelinks.unread(w.conn, camp_of(w, cid)), "the test could not store the linked page"
        assert (sentence or "Keep every clip") in rulelinks.text(w.conn, camp_of(w, cid))
    if place == "member page" and sentence:
        from autoclip import memberrules

        memberrules.store(w.conn, camp_of(w, cid).id, PAGE_PADDING + sentence, w.now)
        assert sentence in memberrules.text(w.conn, camp_of(w, cid))
    return cid


def post_and_read(w, monkeypatch, cid: str) -> tuple[dict, list[dict]]:
    got = watch_covers(w, monkeypatch)
    tries = post_until_tried(w, cid)
    assert len(tries) == 1 and len(got) == 1, f"the clip was not posted: tries {tries}, uploads {got}"
    return tries[0], got


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    fake_ffmpeg(monkeypatch)
    w = make_world(make_env, monkeypatch, tmp_path)
    yield w
    w.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("sentence", FORBIDDING)
def test_ec6_a_forbidding_sentence_in_the_brief_means_no_cover(world, monkeypatch, platform, sentence):
    cid = clip_of(world, platform, sentence)
    sent, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["cover"] is None, f"{sentence!r} forbids a cover, yet {platform} was given {got[0]['cover']}"
    assert has_tag(sent["text"], "#Ad") and "@callofduty" in sent["text"]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("sentence", HARMLESS)
def test_ec6_a_harmless_sentence_keeps_the_cover(world, monkeypatch, platform, sentence):
    cid = clip_of(world, platform, sentence)
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["content"] == JPEG, f"{sentence!r} forbids no cover, yet {platform} got none"


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("place", ["title", "linked page", "member page"])
def test_ec6_the_rule_counts_wherever_the_rule_reader_finds_it(world, monkeypatch, platform, place):
    cid = clip_of(world, platform, RULE_CASE + ".", place)
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["cover"] is None, f"the sentence stands only in the {place}, yet {platform} was given a cover"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_a_linked_page_without_the_sentence_keeps_the_cover(world, monkeypatch, platform):
    cid = clip_of(world, platform, "Use a clear thumbnail.", "linked page")
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["content"] == JPEG


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_the_rest_of_the_post_is_unchanged(make_env, monkeypatch, tmp_path, platform):
    """The same clip of the same campaign, with and without the sentence: only the cover differs."""
    fake_ffmpeg(monkeypatch)
    seen = {}
    for label, sentence in (("free", None), ("forbidden", RULE_CASE + ".")):
        d = tmp_path / label
        d.mkdir()
        w = make_world(make_env, monkeypatch, d, name=label)
        cid = clip_of(w, platform, sentence)
        sent, got = post_and_read(w, monkeypatch, cid)
        seen[label] = (sent["account"], sent["platform"], sent["sha"], sent["text"], sent["title"], got[0]["content"])
        w.conn.close()
    assert seen["free"][5] == JPEG and seen["forbidden"][5] is None
    assert seen["forbidden"][:5] == seen["free"][:5]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_only_the_campaign_that_forbids_loses_its_cover(world, monkeypatch, platform):
    banned = clip_of(world, platform, RULE_CASE + ".", name="banned", campaign=f"cod-{platform}")
    other = clip_of(world, platform, None, name="other", campaign=f"other-{platform}")
    got = watch_covers(world, monkeypatch)
    end_of = {}
    for cid in (banned, other):
        assert post_until_tried(world, cid, hours=60), f"{cid} was never posted"
    for cid in (banned, other):
        video = Path(world.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]).read_bytes()
        end_of[cid] = [g["content"] for g in got if g["sha_video"] == video]
    assert end_of == {banned: [None], other: [JPEG]}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_a_cover_already_cut_on_disk_is_not_sent(world, monkeypatch, platform):
    cid = clip_of(world, platform, "Do not use thumbnails.")
    video = Path(world.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0])
    video.with_suffix(".cover.jpg").write_bytes(JPEG)
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["cover"] is None


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_the_brief_gains_the_sentence_after_the_clip_was_made_and_the_bot_restarts(world, monkeypatch, platform):
    cid = clip_of(world, platform, None)
    change_campaign(world, cid, brief_text=f"{BRIEF} {RULE_CASE}.")
    world.restart()
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["cover"] is None


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_the_second_try_after_a_failed_upload_has_no_cover_either(world, monkeypatch, platform):
    cid = clip_of(world, platform, "Never add a cover.")
    got = watch_covers(world, monkeypatch)
    world.site.script = {("ig1" if platform == "instagram" else "yt1"): ["fail"]}
    post_until_tried(world, cid)
    world.restart()
    world.run(48, stages=("recheck", "post"))
    assert len(got) >= 2, f"there was no second try: {got}"
    assert [g["cover"] for g in got] == [None] * len(got)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_an_exact_caption_clip_has_no_cover_and_keeps_its_text(world, monkeypatch, platform):
    text = "You push the fight. @callofduty\n\n#Ad\n#DMZ"
    cid = clip_of(world, platform, RULE_CASE + ".")
    ec().set(world.conn, cid, text, "Push or head for the exfil?")
    sent, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["cover"] is None
    assert sent["text"] == text


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec6_a_member_page_that_can_not_be_read_leaves_the_cover(world, monkeypatch, platform):
    from autoclip import db

    cid = clip_of(world, platform, None)
    db.kv_set(world.conn, f"memberrules:{camp_of(world, cid).id}", "{no thumbnails, broken")
    _, got = post_and_read(world, monkeypatch, cid)
    assert got[0]["content"] == JPEG


# ---------------------------------------------------------------------------------------------------- the property test
NEGATED_BEFORE = ("No {t}", "Do not use {t}", "Don't add {t}", "Never set {t}", "Post without {t}", "Avoid {t}",
                  "Please do not upload {t}", "No {t} on Instagram")
NEGATED_AFTER = ("{T} are prohibited", "{T} are not allowed", "{T} are forbidden", "{T} are not allowed on YouTube")
QUALIFIED = ("No custom thumbnails", "No custom covers", "No added cover image", "No custom reel covers")
TARGETS = ("covers", "reel covers", "cover images", "thumbnails")
FRIENDLY = ("Use clear {t}", "Make sure your {t} look readable", "Don't forget {t}", "No misleading {t}",
            "Show the squad on {t}")
NAMED_HARMLESS = ("Covers of songs are not allowed", "No cover songs")
NEUTRAL = ("Show real gameplay only", "Do not add background noise", "Never reuse old footage", "Keep it short",
           "Avoid long intros")


def recase(text: str, how: str) -> str:
    return {"as written": text, "upper": text.upper(), "lower": text.lower(), "title": text.title()}[how] \
        if not (how == "title" and "'" in text) else text


@st.composite
def cover_sentences(draw) -> tuple[str, bool]:
    """(sentence or sentences, whether they forbid a cover), the answer known from how they were built."""
    forbids = draw(st.booleans())
    target = draw(st.sampled_from(TARGETS))
    if forbids:
        form = draw(st.sampled_from(NEGATED_BEFORE + NEGATED_AFTER))
        core = draw(st.one_of(st.just(form.format(t=target, T=target.capitalize())), st.sampled_from(QUALIFIED)))
    else:
        core = draw(st.one_of(st.sampled_from(FRIENDLY).map(lambda f: f.format(t=target)),
                              st.sampled_from(NAMED_HARMLESS)))
    core = recase(core, draw(st.sampled_from(["as written", "upper", "lower", "title"])))
    before = draw(st.lists(st.sampled_from(NEUTRAL), max_size=2))
    after = draw(st.lists(st.sampled_from(NEUTRAL), max_size=2))
    if draw(st.booleans()):
        core = core.replace("'", "\u2019")
    if draw(st.booleans()):  # one sentence per line, no full stops (R9)
        return "\n".join(before + [core] + after), forbids
    return " ".join(s + "." for s in before + [core] + after), forbids


@pytest.fixture
def new_world(make_env, monkeypatch):
    fake_ffmpeg(monkeypatch)
    root = tempfile.TemporaryDirectory(prefix="cover-")
    opened: list = []
    seq = itertools.count()

    def make():
        for old in opened:
            old.conn.close()
        opened.clear()
        n = next(seq)
        d = Path(root.name) / str(n)
        d.mkdir()
        w = make_world(make_env, monkeypatch, d, name=f"c{n}")
        opened.append(w)
        return w

    yield make
    for old in opened:
        old.conn.close()
    root.cleanup()


@seed(SEED)
@settings(max_examples=60, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(made=cover_sentences(), place=st.sampled_from(PLACES), platform=st.sampled_from(PLATFORMS))
def test_ec6_no_cover_exactly_when_the_rule_text_forbids_it(new_world, monkeypatch, made, place, platform):
    sentence, forbids = made
    if place == "linked page" and "\n" in sentence:
        place = "brief"  # the page reader joins the lines of a page, so line breaks are tried elsewhere
    w = new_world()
    cid = clip_of(w, platform, sentence, place)
    _, got = post_and_read(w, monkeypatch, cid)
    if forbids:
        assert got[0]["cover"] is None, f"{sentence!r} in the {place} forbids a cover, {platform} got one"
    else:
        assert got[0]["content"] == JPEG, f"{sentence!r} in the {place} forbids no cover, {platform} got none"
