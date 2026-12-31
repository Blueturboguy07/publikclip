"""EC7 (docs/INVARIANTS.md, a post is claimed once): what the later check may take for "this post".

The bot's own two look-up drivers run here, on a fake Instagram profile and a fake Studio list: pages that show what is
live, whole or cut with an ellipsis as the sites do. Uploading stays faked. The answer of every case follows from the
rule: a candidate matches only when what the page shows agrees with the whole caption (YouTube: title), an id recorded
for another post is never taken, and unless exactly one matches the post stays unknown.
"""
from __future__ import annotations

import contextlib
import itertools
import re
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from exactkit import ACCOUNT_OF, PLATFORMS, change_campaign, ec, make_world, paid, post_until_tried


def _real_finders():
    from autoclip.post import instagram, youtube

    return instagram.find_recent_post, youtube.find_recent_post


REAL_FIND_REEL, REAL_FIND_SHORT = _real_finders()  # taken before any world puts its fakes in their place

SEED = 20261223
LEAD = "You found something good and then you hear the footsteps coming closer to you. "  # more than 60 characters
TLEAD = "This raid nearly cost the whole squad at the end "  # titles are at most 69 characters, so they share 53
assert len(LEAD) > 60


def caption_of(tail: str) -> str:
    return f"{LEAD}This time {tail}. @callofduty\n\n#Ad"


def title_of(tail: str) -> str:
    out = f"{TLEAD}{tail}"
    assert len(out) <= 69 and len(TLEAD) > 40
    return out


def cut(text: str, at: int, dots: str = "...") -> str:
    return text[:at].rstrip() + dots


# ------------------------------------------------------------------------------------------------ the two fake sites
class Node:
    def __init__(self, text: str = "", attrs: dict | None = None, children=None):
        self.text, self.attrs, self.children = text, attrs or {}, children or {}

    first = property(lambda self: self)

    def get_attribute(self, name, **_k):
        return self.attrs.get(name, "")

    def inner_text(self, **_k):
        return self.text

    text_content = inner_text

    def count(self):
        return 1

    def all(self):
        return [self]

    def locator(self, selector, **_k):
        for key, node in self.children.items():
            if key in selector:
                return node
        return Nodes([])

    def wait_for(self, **_k):
        return None


class Nodes(Node):
    def __init__(self, items: list):
        super().__init__()
        self.items = items

    first = property(lambda self: self.items[0] if self.items else Node())

    def count(self):
        return len(self.items)

    def nth(self, i):
        return self.items[i]

    def all(self):
        return list(self.items)


class Page:
    """`live()` gives the account's posts, oldest first, each {code, shown_text, shown_title}; newest are listed first."""

    def __init__(self, platform: str, account: str, live):
        self.platform, self.account, self.live, self.url = platform, account, live, "about:blank"

    def goto(self, url, **_k):
        self.url = url

    def wait_for_timeout(self, *_a):
        return None

    def evaluate(self, *_a, **_k):
        return None

    def locator(self, selector, **_k):
        posts = list(reversed(self.live(self.account)))
        if self.platform == "youtube":
            rows = [Node(children={"video-title": Node(p["shown_title"], {"title": p["shown_title"]}),
                                   "/video/": Node(attrs={"href": f"/video/{p['code']}/edit"})}) for p in posts]
            return Nodes(rows) if "ytcp-video-row" in selector else Nodes([])
        here = next((p for p in posts if f"/{p['code']}/" in self.url), None)
        if "meta" in selector and here is not None:
            if "owner_user_id" in selector:
                return Node(attrs={"content": "1"})
            if "og:url" in selector:
                return Node(attrs={"content": self.url})
            shown = f'3 likes, 0 comments - {self.account}.clips on December 23, 2026: "{here["shown_text"]}". '
            return Node(attrs={"content": shown})
        if selector.strip().startswith("h1") and here is not None:
            return Node(here["shown_text"])
        if "/reel/" in selector or "/p/" in selector:
            return Nodes([Node(attrs={"href": f"/{self.account}.clips/reel/{p['code']}/"}) for p in posts])
        return Nodes([])


def open_sites(monkeypatch, platform_of, live) -> None:
    """Put the bot's real look-up drivers in front of the fake pages."""
    from autoclip.post import browser as B
    from autoclip.post import instagram, youtube

    @contextlib.contextmanager
    def open_profile(profile_dir, **_k):
        account = Path(profile_dir).name
        ctx = SimpleNamespace(cookies=lambda *_a: [{"name": "ds_user_id", "value": "1"}])
        yield ctx, Page(platform_of(account), account, live)

    monkeypatch.setattr(B, "open_profile", open_profile)
    monkeypatch.setattr(B, "save_evidence", lambda *a, **k: None)
    monkeypatch.setattr(instagram, "find_recent_post", REAL_FIND_REEL)
    monkeypatch.setattr(youtube, "find_recent_post", REAL_FIND_SHORT)
    monkeypatch.setattr(instagram, "_logged_in", lambda *a, **k: None)
    monkeypatch.setattr(instagram, "_identity", lambda _ctx, _page, handle: ("1", handle))
    monkeypatch.setattr(youtube, "settle_signin_prompt", lambda *a, **k: None)


# ------------------------------------------------------------------------------------------- end to end, to submission
@pytest.fixture
def sites(make_env, monkeypatch, tmp_path):
    """A world whose later check reads fake pages. `shown[code]` changes how a live post is displayed; `extra` are
    posts on the profile that the bot's database knows nothing about."""
    w = make_world(make_env, monkeypatch, tmp_path)
    w.shown, w.extra = {}, []

    def live(account):
        mine = [dict(code=r["code"], shown_text=r["text"], shown_title=r["title"] or "") for r in w.site.live
                if r["account"] == account]
        out = [e for e in w.extra if e["account"] == account] + mine
        return [{**p, **w.shown.get(p["code"], {})} for p in out]

    open_sites(monkeypatch, w.platforms.__getitem__, live)
    yield w
    w.conn.close()


def stored_clip(w, platform, tail, name):
    cid = paid(w, name, platform)
    ec().set(w.conn, cid, caption_of(tail), title_of(tail))
    return cid


def post_of(w, cid):
    rows = w.rows("SELECT id, status, post_id FROM posts WHERE clip_id=?", (cid,))
    assert len(rows) == 1, [tuple(r) for r in rows]
    return tuple(rows[0])


def check_later(w, hours=4):
    uploads = len(w.site.attempts)
    w.run(hours, stages=("recheck", "submit"))
    assert len(w.site.attempts) == uploads, "the check uploaded something"


def submitted(w) -> list[int]:
    return [c["post_id"] for c in w.desk.calls]


def assert_claimed(w, cid, code):
    pid, status, post_id = post_of(w, cid)
    assert (status, post_id) == ("published", code)
    assert submitted(w).count(pid) == 1


def assert_still_unknown(w, cid):
    pid, status, post_id = post_of(w, cid)
    assert status == "unknown", f"the post was taken as {status} with {post_id}"
    assert pid not in submitted(w)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("second_tail", ["the door opens", "the wall falls"], ids=["differs after 60", "same text"])
def test_ec7_the_first_post_is_never_taken_for_the_second(sites, platform, second_tail):
    """The rule's case: the first is live, the second is not."""
    w = sites
    first = stored_clip(w, platform, "the wall falls", "first")
    post_until_tried(w, first)
    w.run(1, stages=("recheck", "submit"))
    code = w.site.live[0]["code"]
    assert post_of(w, first)[1:] == ("published", code)
    second = stored_clip(w, platform, second_tail, "second")
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_dead"]}
    post_until_tried(w, second, hours=60)
    check_later(w)
    assert_still_unknown(w, second)
    assert post_of(w, first)[1:] == ("published", code)


def unknown_post(w, platform, tail="the wall falls", outcome="unknown_dead"):
    cid = stored_clip(w, platform, tail, "mine")
    w.site.script = {ACCOUNT_OF[platform]: [outcome]}
    assert post_until_tried(w, cid)
    assert post_of(w, cid)[1] == "unknown"
    return cid


def stranger(w, platform, tail, code="HANDMADE001", **shown):
    w.extra.append(dict(account=ACCOUNT_OF[platform], code=code, shown_text=caption_of(tail), shown_title=title_of(tail)))
    w.shown[code] = shown


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_a_post_that_only_starts_the_same_is_not_this_one(sites, platform):
    w = sites
    cid = unknown_post(w, platform)
    stranger(w, platform, "the door opens")
    check_later(w)
    assert_still_unknown(w, cid)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_a_shorter_text_that_is_not_marked_as_cut_is_not_this_one(sites, platform):
    w = sites
    cid = unknown_post(w, platform)
    stranger(w, platform, "the wall falls", shown_text=caption_of("the wall falls")[:70],
             shown_title=title_of("the wall falls")[:52])
    check_later(w)
    assert_still_unknown(w, cid)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_a_cut_text_must_agree_up_to_the_cut(sites, platform):
    w = sites
    cid = unknown_post(w, platform)
    stranger(w, platform, "the door opens", shown_text=cut(caption_of("the door opens"), len(LEAD) + 17),
             shown_title=cut(title_of("the door opens"), len(TLEAD) + 7))
    check_later(w)
    assert_still_unknown(w, cid)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_two_posts_that_both_match_leave_it_unknown(sites, platform):
    w = sites
    cid = unknown_post(w, platform)
    stranger(w, platform, "the wall falls", "HANDMADE001")
    stranger(w, platform, "the wall falls", "HANDMADE002")
    check_later(w)
    assert_still_unknown(w, cid)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("display", ["whole", "lines joined", "cut with dots", "cut with an ellipsis"])
def test_ec7_the_own_post_is_found_and_submitted(sites, platform, display):
    w = sites
    cid = stored_clip(w, platform, "the wall falls", "mine")
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_live"]}
    assert post_until_tried(w, cid)
    code = w.site.live[0]["code"]
    text, title = caption_of("the wall falls"), title_of("the wall falls")
    if display == "lines joined":
        w.shown[code] = dict(shown_text=" ".join(text.split()), shown_title=f" {title} ")
    elif display.startswith("cut"):
        dots = "..." if display == "cut with dots" else "\u2026"
        w.shown[code] = dict(shown_text=cut(text, len(LEAD) + 8, dots), shown_title=cut(title, len(TLEAD) + 2, dots))
    stranger(w, platform, "the door opens")  # a similar one is on the profile too
    check_later(w)
    assert_claimed(w, cid, code)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_a_recorded_id_is_passed_over_for_the_one_that_is_left(sites, platform):
    w = sites
    first = stored_clip(w, platform, "the wall falls", "first")
    post_until_tried(w, first)
    w.run(1, stages=("recheck", "submit"))
    old = w.site.live[0]["code"]
    second = stored_clip(w, platform, "the wall falls", "second")
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_live"]}
    post_until_tried(w, second, hours=60)
    new = w.site.live[1]["code"]
    check_later(w)
    assert_claimed(w, second, new)
    assert post_of(w, first)[2] == old


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_an_id_recorded_only_as_a_link_is_not_taken(sites, platform):
    w = sites
    cid = unknown_post(w, platform)
    stranger(w, platform, "the wall falls", "HANDMADE001")
    url = {"instagram": "https://www.instagram.com/reel/HANDMADE001/",
           "youtube": "https://www.youtube.com/shorts/HANDMADE001"}[platform]
    w.env.seed.post(ACCOUNT_OF[platform], w.now - timedelta(days=3), platform=platform, campaign_id=f"cod-{platform}",
                    key="by-hand", status="published", post_url=url)
    w.conn.execute("UPDATE posts SET post_id=NULL WHERE idempotency_key='by-hand'")  # the seed helper makes one up
    w.conn.commit()
    assert w.rows("SELECT post_id FROM posts WHERE idempotency_key='by-hand'")[0][0] is None
    check_later(w)
    assert_still_unknown(w, cid)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_holds_without_an_exact_caption_too(sites, platform):
    w = sites
    cid = paid(w, "bot", platform, hook="Two enemies are left in the bunker and there is exactly one bullet for both")
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_dead"]}
    sent = post_until_tried(w, cid)[0]
    title = sent["title"] or ""
    w.extra.append(dict(account=ACCOUNT_OF[platform], code="HANDMADE001",
                        shown_text=sent["text"][:62] + " and a different ending altogether #Ad",
                        shown_title=title[:61] + " zz"))
    check_later(w)
    assert_still_unknown(w, cid)


QUOTED = {
    "starts with a quotation mark": '"Run," is all he said.\n\nThen the door opens. @callofduty\n\n#Ad',
    "ends with a quotation mark": '#Ad @callofduty\n\nAll he said was "run"',
    "wrapped in quotation marks": '"#Ad is what you hear before the footsteps of @callofduty"',
    "starts with a curly quotation mark": '\u201cRun\u201d: "now". @callofduty\n#Ad',
}


@pytest.mark.parametrize("caption", QUOTED.values(), ids=QUOTED.keys())
def test_ec7_a_caption_in_quotation_marks_is_found(sites, caption):
    """The description reads `... on December 23, 2026: "CAPTION". `, line breaks kept."""
    w = sites
    cid = paid(w, "quoted", "instagram")
    ec().set(w.conn, cid, caption, "Would you run?")
    w.site.script = {ACCOUNT_OF["instagram"]: ["unknown_live"]}
    assert post_until_tried(w, cid)
    code = w.site.live[0]["code"]
    check_later(w)
    assert_claimed(w, cid, code)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec7_the_text_looked_for_is_the_one_that_was_handed_to_the_site(sites, platform):
    """The bot's own caption: the campaign asks for another tag and mention after the post was made."""
    w = sites
    cid = paid(w, "bot", platform)
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_live"]}
    sent = post_until_tried(w, cid)[0]
    code = w.site.live[0]["code"]
    change_campaign(w, cid, required_tags=["#Ad", "#NewSeason"], required_mentions=["@callofduty", "@activision"])
    assert "#NewSeason" not in sent["text"]
    check_later(w)
    assert_claimed(w, cid, code)


# ---------------------------------------------------------------------------------------------------- the property test
KINDS = ("whole", "lines joined", "other ending", "cut", "cut of another", "shorter, not marked")


@pytest.fixture
def new_sites(make_env, monkeypatch):
    root = tempfile.TemporaryDirectory(prefix="recheck-")
    opened: list = []
    seq = itertools.count()

    def make(live):
        for old in opened:
            old.conn.close()
        opened.clear()
        n = next(seq)
        d = Path(root.name) / str(n)
        d.mkdir()
        w = make_world(make_env, monkeypatch, d, name=f"r{n}")
        open_sites(monkeypatch, w.platforms.__getitem__, live)
        opened.append(w)
        return w

    yield make
    for old in opened:
        old.conn.close()
    root.cleanup()


@seed(SEED)
@settings(max_examples=60, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(data=st.data(), platform=st.sampled_from(PLATFORMS),
       shapes=st.lists(st.tuples(st.sampled_from(KINDS), st.booleans()), max_size=4),
       dots=st.sampled_from(["...", "\u2026"]))
def test_ec7_a_post_is_claimed_once(new_sites, data, platform, shapes, dots):
    from autoclip import post

    mine, other = "the wall falls", "the door opens"
    text, title = caption_of(mine), title_of(mine)
    live, recorded, matching = [], [], []
    for i, (kind, taken) in enumerate(shapes):
        code = f"CODE{i:03d}abcd"
        t, h = text, title
        if kind == "lines joined":
            t = " ".join(text.split())
        elif kind == "other ending":
            t, h = caption_of(other), title_of(other)
        elif kind == "cut":
            t = cut(text, data.draw(st.integers(30, len(text) - 6)), dots)
            h = cut(title, data.draw(st.integers(25, len(title) - 1)), dots)
        elif kind == "cut of another":  # cut after the place where the two differ
            t = cut(caption_of(other), data.draw(st.integers(len(LEAD) + 16, len(text) - 3)), dots)
            h = cut(title_of(other), data.draw(st.integers(len(TLEAD) + 5, len(title) - 1)), dots)
        elif kind == "shorter, not marked":
            t = text[:data.draw(st.integers(45, len(LEAD)))]
            h = title[:data.draw(st.integers(42, len(TLEAD)))]
        live.append(dict(code=code, shown_text=t, shown_title=h))
        if taken:
            recorded.append(code)
        elif kind in ("whole", "lines joined", "cut"):
            matching.append(code)

    w = new_sites(lambda _account: live)
    acct = ACCOUNT_OF[platform]
    cid = paid(w, "mine", platform)
    ec().set(w.conn, cid, text, title)
    for n, code in enumerate(recorded):
        w.env.seed.post(acct, w.now - timedelta(days=2, hours=n), platform=platform, campaign_id=f"cod-{platform}",
                        key=f"old-{code}", status="published", post_id=code, post_url=f"https://x.example/{code}/")
    path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    w.env.seed.post(acct, w.now - timedelta(minutes=30), platform=platform, campaign_id=f"cod-{platform}",
                    video_path=path, key="mine", status="unknown")
    assert int(w.rows("SELECT clip_id FROM posts WHERE idempotency_key='mine'")[0][0]) == int(cid)

    res = post.recheck_unknown(w.cfg, w.conn, "mine", caption=text, hashtags=[])
    row = w.rows("SELECT status, post_id FROM posts WHERE idempotency_key='mine'")[0]
    if len(matching) == 1:
        assert (res.status, row[0], row[1]) == ("published", "published", matching[0]), (shapes, live)
    else:
        assert (res.status, row[0]) == ("unknown", "unknown"), (res.status, row[1], shapes, live)
    assert w.site.attempts == []
