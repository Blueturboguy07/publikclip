"""Rules YN1 to YN4 (docs/INVARIANTS.md, "The YouTube title names the clip"), written from the rules only.

Real incident (2026-12-30): five Shorts were live with only the campaign name as title although a good title was stored
with each clip. The posting tests here run the loop's real posting pass and the real post(); only the site (browser
profile, uploader, public check) is faked.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re
from contextlib import contextmanager

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from conftest import make_campaign
from loopkit import loop_accounts, utcnow

SEED = 20261230

BEAST_NAME = "Beast Games 3 Episode 6"
BEAST_LINE = ("#mrbeastpartner Only pink and orange remain in Beast Games 3 Episode 6 with one million dollars on the "
              "table. Would you collude to both move on or risk being out?")
BEAST_TITLE = "Can you trust them with one million dollars on the table?"
PAT_NAME = "Pat Ridge | Viral Clips 2"
PAT_LINE = ("#VyroPartner The police are here after hands were put on Madison and the residents were threatened. They "
            "are trying to help, so is it consequence time?")
PAT_TITLE = "Consequence time for Nick after messing up the door"
REAL = [(BEAST_NAME, BEAST_LINE, BEAST_TITLE, "#mrbeastpartner"), (PAT_NAME, PAT_LINE, PAT_TITLE, "#VyroPartner")]

_serial = itertools.count()


# ---- the rule's definitions, written out ------------------------------------------------------------------------

def _plain(x: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[<>]", "", re.sub(r"#\w+", "", x))).strip()


def _words(x: str) -> list[str]:
    return re.findall(r"[^\W_]+", x.lower())


def S(x: str) -> str:
    from autoclip.post.lines import whole_title

    return whole_title(x, 69)


def own(x: str, name: str) -> str:
    return "" if _words(re.sub(r"#\w+", "", x)) == _words(name) else S(_plain(x))


def first_line(caption: str) -> str:
    return _plain((caption.strip().split("\n") or [""])[0])


# ---- the pure contract --------------------------------------------------------------------------------------------

def campaign(name=BEAST_NAME, tag="#mrbeastpartner", **over):
    return make_campaign(title=name, platforms=["youtube"], cpm_by_platform={"youtube": 3.0}, required_tags=[tag],
                         required_mentions=[], **over)


def record(checked_title="", title="", line=""):
    from autoclip.types import ClipRecord

    return ClipRecord(id="c1", campaign_id="cr-1", source_sha256="s", path="/nowhere.mp4", caption_text=line,
                      title=title, checked_title=checked_title)


def ask(caption, camp, *, clip=None, exact=None, platform="youtube", tags=()):
    from autoclip.post import paid_text

    return paid_text(platform, caption, list(tags), exact, camp, clip=clip)


def title_of(caption, camp, checked="", stored="", **kw):
    return ask(caption, camp, clip=record(checked, stored), **kw)[1]


# ---- the real flow ------------------------------------------------------------------------------------------------

def fake_site(monkeypatch) -> list[dict]:
    from autoclip import post as postmod
    from autoclip.post import browser, youtube
    from autoclip.post.browser import Outcome

    seen: list[dict] = []

    def upload_short(_ctx, _page, *, title, description, mark_unknown=None, paid_promotion=None, **_kw):
        if paid_promotion is not None:
            paid_promotion(True)
        if mark_unknown:
            mark_unknown()
        seen.append({"title": title, "description": description})
        return Outcome(post_url="https://www.youtube.com/shorts/abcdefghijk", post_id="abcdefghijk", notes=[])

    @contextmanager
    def opened(*_a, **_k):
        yield object(), object()

    @contextmanager
    def locks(*_a, **_k):
        yield

    monkeypatch.setattr(youtube, "upload_short", upload_short)
    monkeypatch.setattr(youtube, "check_short", lambda *_a, **_k: True)
    monkeypatch.setattr(browser, "open_profile", opened)
    monkeypatch.setattr(browser, "browser_locks", locks)
    monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, "ok"))
    return seen


def stored_world(make_env, tmp_path, *, name, line, checked, tag, stored="", kind="clipping"):
    """A home holding one joined campaign and one ready YouTube clip."""
    from autoclip import db
    from autoclip.types import ClipRecord

    n = next(_serial)
    accounts = [dict(a, niche="", channel_id="UC" + "c" * 22) for a in loop_accounts()]  # no niche: the account takes any campaign
    env = make_env(accounts, home_name=f"yn{n}")
    camp = campaign(name, tag, kind=kind)
    env.seed.campaign(camp)
    env.conn.execute("UPDATE campaigns SET status='picked' WHERE id=?", (camp.id,))
    env.conn.commit()
    video = tmp_path / f"clip{n}.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + str(n).encode() + b"\x00" * 2048)
    clip = ClipRecord(id=f"yn-{n}", campaign_id=camp.id, source_sha256=f"src{n}", path=str(video), duration_s=32.0,
                      score=80.0, best_platform="youtube", originality=["context_card"], phash=f"ph{n}",
                      caption_text=line, hashtags=["#podcast", "#startup", "#founder"], title=stored,
                      checked_title=checked)
    db.save_clip(env.conn, clip)
    return env, camp, clip


def post_pass(env, clip, seen):
    from autoclip import db, loop
    from autoclip.post import read_handed_text

    before = len(seen)
    actions = loop.post_stage(env.conn, env.cfg, utcnow(), account_id="yt1")
    assert len(seen) == before + 1, f"the clip was not posted: {actions}"
    row = env.conn.execute("SELECT idempotency_key FROM posts WHERE clip_id=?", (clip.id,)).fetchone()
    kv = db.kv_get(env.conn, f"handed_text:{row[0]}")
    assert kv and list(read_handed_text(env.conn, row[0])) == json.loads(kv)
    return seen[-1]["title"], json.loads(kv)


def views(env, camp, clip, capsys):
    """(approval view, app caption view, exact-caption --show) titles."""
    from autoclip import appbridge, approvals, cli, db

    approval = approvals.caption(env.conn, db.get_clip(env.conn, clip.id), db.get_campaign(env.conn, camp.id),
                                 env.cfg.account("yt1"))[1]
    app = appbridge.verb_caption_get(env.cfg, clip_id=clip.id)
    assert app.get("title") is not None, app
    capsys.readouterr()
    assert cli.main(["exact-caption", clip.id, "--show"]) == 0
    shown = re.search(r"^title: (.*)$", capsys.readouterr().out, re.M)
    assert shown
    return approval, app["title"], shown.group(1)


# ---- examples: the real incident ----------------------------------------------------------------------------------

@pytest.mark.parametrize("name, line, checked, tag", REAL, ids=["beast", "patridge"])
def test_yn1_yn3_the_loop_hands_the_stored_title_to_youtube_and_every_view_shows_it(
    make_env, tmp_path, monkeypatch, capsys, public, name, line, checked, tag
):
    seen = fake_site(monkeypatch)
    env, camp, clip = stored_world(make_env, tmp_path, name=name, line=line, checked=checked, tag=tag)
    approval, app, shown = views(env, camp, clip, capsys)
    uploaded, handed = post_pass(env, clip, seen)
    assert uploaded == checked
    assert handed[1] == checked
    assert (approval, app, shown) == (checked, checked, checked)
    assert handed[0] == seen[-1]["description"]


@pytest.mark.parametrize("name, line, checked, tag", REAL, ids=["beast", "patridge"])
def test_yn2_without_a_written_title_the_loop_uses_the_stored_title(
    make_env, tmp_path, monkeypatch, capsys, public, name, line, checked, tag
):
    seen = fake_site(monkeypatch)
    env, camp, clip = stored_world(make_env, tmp_path, name=name, line=line, checked="", tag=tag, stored=checked)
    approval, app, shown = views(env, camp, clip, capsys)
    uploaded, handed = post_pass(env, clip, seen)
    assert (uploaded, handed[1], approval, app, shown) == (checked,) * 5


# ---- YN1 edges ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["clipping", "music", "gaming", "ugc"])
@pytest.mark.parametrize("line", [BEAST_LINE, "#mrbeastpartner A short line that is complete.", "", "#mrbeastpartner"])
def test_yn1_written_title_wins_for_every_kind_and_caption(kind, line):
    assert title_of(line, campaign(kind=kind), BEAST_TITLE, "A different stored title") == BEAST_TITLE


@pytest.mark.parametrize("written, expected", [
    ("Can you trust them? #shorts #beastgames", "Can you trust them?"),
    ("Can <you> trust them?", "Can you trust them?"),
    ("Who wins the million? The last two players have to decide in one room before the timer ends",
     "Who wins the million?"),
    ("x" * 30 + " " + "y" * 33 + " done", "x" * 30 + " " + "y" * 33 + " done"),  # exactly 69 characters
])
def test_yn1_written_title_is_cleaned_and_kept_whole(written, expected):
    assert len(expected) <= 69
    assert title_of(BEAST_LINE, campaign(), written) == expected


def test_yn1_written_title_is_masked_like_other_titles():
    from autoclip.mild_words import mask_text

    written = "What the fuck happened at the door?"
    assert mask_text(written) != written
    assert title_of(BEAST_LINE, campaign(), written) == mask_text(written)


# ---- YN2 edges ----------------------------------------------------------------------------------------------------

UNUSABLE = [
    "", "   ", BEAST_NAME, "beast games 3 episode 6", "BEAST GAMES 3: EPISODE 6!", "#shorts #beastgames", "<>",
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen",  # long, no sentence
]


@pytest.mark.parametrize("written", UNUSABLE)
def test_yn2_unusable_written_title_falls_to_the_stored_title(written):
    assert title_of(BEAST_LINE, campaign(), written, "Pink and orange face the last vote") == \
        "Pink and orange face the last vote"


@pytest.mark.parametrize("written", UNUSABLE)
@pytest.mark.parametrize("stored", ["", "beast games 3, episode 6", "word " * 20])
def test_yn2_campaign_name_is_the_last_resort(written, stored):
    assert title_of(BEAST_LINE, campaign(), written, stored) == BEAST_NAME


def test_yn2_a_usable_caption_line_still_gives_the_title():
    line = "#mrbeastpartner Only two teams are left standing."
    camp = campaign()
    assert title_of(line, camp, "", "Stored title that must not be used") == ask(line, camp)[1]
    assert title_of(line, camp, "", "Stored title that must not be used") == "Only two teams are left standing."


def test_yn2_music_campaign_does_not_take_the_stored_title():
    camp = campaign(kind="music")
    assert title_of(BEAST_LINE, camp, "", "Pink and orange face the last vote") == ask(BEAST_LINE, camp)[1]


@pytest.mark.parametrize("line", ["", "#mrbeastpartner", "#mrbeastpartner\nMore text here."])
def test_yn2_a_first_line_with_no_words_still_gives_a_title(line):
    camp = campaign()
    assert title_of(line, camp, "", "Pink and orange face the last vote") == "Pink and orange face the last vote"
    assert title_of(line, camp) == BEAST_NAME


def test_yn2_no_caption_line_and_no_titles_gives_the_campaign_name():
    assert title_of("", campaign(), "", "") == BEAST_NAME


@pytest.mark.parametrize("tagged", ["#shorts " + BEAST_NAME, BEAST_NAME + " #viral #fyp"])
def test_yn2_the_campaign_name_with_hashtags_is_still_only_the_campaign_name(tagged):
    camp = campaign()
    assert title_of(BEAST_LINE, camp, tagged, "Pink and orange face the last vote") == \
        "Pink and orange face the last vote"
    assert title_of("", camp, tagged, tagged) == BEAST_NAME


# ---- YN4 ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ["instagram", "tiktok"])
@pytest.mark.parametrize("name, line, checked, tag", REAL, ids=["beast", "patridge"])
def test_yn4_instagram_and_tiktok_are_unchanged(platform, name, line, checked, tag):
    camp = campaign(name, tag)
    assert ask(line, camp, clip=record(checked, "Stored"), platform=platform) == ask(line, camp, platform=platform)


@pytest.mark.parametrize("name, line, checked, tag", REAL, ids=["beast", "patridge"])
def test_yn4_caption_text_and_the_answer_without_a_clip_do_not_move(name, line, checked, tag):
    camp = campaign(name, tag)
    bare = ask(line, camp)
    assert bare[1] == name  # as before: neither real line holds a usable sentence
    assert ask(line, camp, clip=None) == bare
    assert ask(line, camp, clip=record(checked))[0] == bare[0]


def test_yn4_exact_caption_keeps_its_own_title():
    exact = (f"{BEAST_LINE}\n\n#mrbeastpartner", "My exact title")
    camp = campaign()
    got = ask(exact[0], camp, clip=record(BEAST_TITLE, "Stored"), exact=exact)
    assert got == ask(exact[0], camp, exact=exact)
    assert got[1] == "My exact title"


def test_yn3_yn4_exact_caption_title_reaches_the_uploader_and_every_view(
    make_env, tmp_path, monkeypatch, capsys, public
):
    from autoclip import exactcaption

    seen = fake_site(monkeypatch)
    env, camp, clip = stored_world(make_env, tmp_path, name=BEAST_NAME, line=BEAST_LINE, checked=BEAST_TITLE,
                                   tag="#mrbeastpartner")
    caption = "Two teams left. #mrbeastpartner"
    exactcaption.set(env.conn, clip.id, caption, "My exact title")
    approval, app, shown = views(env, camp, clip, capsys)
    uploaded, handed = post_pass(env, clip, seen)
    assert (uploaded, handed, approval, app, shown) == (
        "My exact title", [caption, "My exact title"], "My exact title", "My exact title", "My exact title")


def test_yn4_warm_up_title_in_the_approval_view_does_not_move(make_env):
    from autoclip import approvals

    env = make_env(loop_accounts(), home_name="yn-warm")
    camp = make_campaign(id="warm-1", source="warmup", title=BEAST_NAME, platforms=["youtube"], required_tags=[],
                         required_mentions=[])

    def shown(checked):
        return approvals.caption(env.conn, record(checked, "Stored", "A plain line about the game."), camp,
                                 env.cfg.account("yt1"))

    assert shown("A written title here") == shown("")


def test_yn4_stored_unpaid_clip_keeps_its_stored_title(make_env, tmp_path, capsys):
    from autoclip import appbridge, cli, unpaid

    env = make_env(loop_accounts(), home_name="yn-unpaid")
    video = tmp_path / "unpaid.mp4"
    video.write_bytes(b"\x00" * 2048)
    unpaid.add(env.conn, env.cfg, "u1", video, "yt1", "My own caption.\n\nCC BY 4.0", ["#shorts"], "My own title",
               sha256=hashlib.sha256(video.read_bytes()).hexdigest(), licence="CC BY 4.0", layers=[{"type": "caption"}], duration_s=24.0, phash="ab" * 8,
               before_paid=False)
    def titles():
        app = appbridge.verb_caption_get(env.cfg, clip_id="u1")["title"]
        capsys.readouterr()
        assert cli.main(["exact-caption", "u1", "--show"]) == 0
        return app, re.search(r"^title: (.*)$", capsys.readouterr().out, re.M).group(1)

    before = titles()
    row = env.conn.execute("SELECT json FROM clips WHERE id='u1'").fetchone()
    env.conn.execute("UPDATE clips SET json=? WHERE id='u1'",
                     (json.dumps(dict(json.loads(row[0]), checked_title=BEAST_TITLE)),))
    env.conn.commit()
    assert titles() == before
    assert BEAST_TITLE not in before


# ---- properties, one per rule -------------------------------------------------------------------------------------

_WORD = st.sampled_from("Nick Madison door police money table team pink orange vote final winner house "
                        "trust timer game round player risk prize".split())
_NAMES = st.sampled_from([BEAST_NAME, PAT_NAME, "Acme Launch Clips", "Daily Show"])


@st.composite
def _sentence(draw, max_words=20):
    words = draw(st.lists(_WORD, min_size=1, max_size=max_words))
    return " ".join(words).capitalize() + draw(st.sampled_from([".", "?", "!", ""]))


@st.composite
def _text(draw, name):
    """Anything a stored title or a caption line may hold."""
    kind = draw(st.sampled_from(["empty", "name", "plain", "two", "tags", "angles"]))
    if kind == "empty":
        return ""
    if kind == "name":
        return draw(st.sampled_from([name, name.lower(), name.upper(), name + "!", "  " + name.replace(" ", " - ")]))
    body = draw(_sentence())
    if kind == "two":
        return body + " " + draw(_sentence())
    if kind == "tags":
        return draw(st.sampled_from(["#shorts ", "#viral #fyp "])) + body
    if kind == "angles":
        return "<" + body + ">"
    return body


@st.composite
def _case(draw):
    name = draw(_NAMES)
    return (name, draw(_text(name)), draw(_text(name)), draw(_text(name)),
            draw(st.sampled_from(["clipping", "music", "gaming"])))


_PURE = settings(max_examples=300, deadline=None, database=None)


@seed(SEED)
@_PURE
@given(_case())
def test_property_YN1_the_written_title_is_the_title(case):
    name, caption, checked, stored, kind = case
    if own(checked, name):
        assert title_of(caption, campaign(name, kind=kind), checked, stored) == own(checked, name)


@seed(SEED)
@_PURE
@given(_case())
def test_property_YN2_the_campaign_name_is_the_last_resort(case):
    name, caption, checked, stored, kind = case
    if own(checked, name):
        return
    camp = campaign(name, kind=kind)
    got, before = title_of(caption, camp, checked, stored), ask(caption, camp)[1]
    if kind != "music" and not S(first_line(caption)):
        assert got == (own(stored, name) or name)
    else:
        assert got == before


@seed(SEED)
@settings(max_examples=25, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(_case())
def test_property_YN3_one_title_everywhere(make_env, tmp_path, monkeypatch, capsys, public, case):
    name, caption, checked, stored, kind = case
    seen = fake_site(monkeypatch)
    env, camp, clip = stored_world(make_env, tmp_path, name=name, line=caption or "A moment.", checked=checked,
                                   tag="#mrbeastpartner", stored=stored, kind="clipping")
    try:
        approval, app, shown = views(env, camp, clip, capsys)
        uploaded, handed = post_pass(env, clip, seen)
        assert approval == app == shown == handed[1] == uploaded
        if own(checked, name):
            assert uploaded == own(checked, name)
    finally:
        env.conn.close()


@seed(SEED)
@_PURE
@given(_case(), st.sampled_from(["youtube", "instagram", "tiktok"]), st.booleans())
def test_property_YN4_nothing_else_moves(case, platform, has_exact):
    name, caption, checked, stored, kind = case
    camp = campaign(name, kind=kind)
    exact = (caption, "Exact title here") if has_exact else None
    bare = ask(caption, camp, exact=exact, platform=platform)
    got = ask(caption, camp, clip=record(checked, stored), exact=exact, platform=platform)
    assert got[0] == bare[0]
    if platform != "youtube" or has_exact:
        assert got == bare
