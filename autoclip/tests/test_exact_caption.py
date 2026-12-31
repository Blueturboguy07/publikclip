"""Example tests for EC1, EC2, EC3, the command and the EC5 checks that still apply to an exact caption."""
from __future__ import annotations

import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from exactkit import (CAPTION, DISCLOSURE, HOOKS, MENTION, PLATFORMS, SOURCE, TITLE, ACCOUNT_OF, camp_of,
                      change_campaign, ec, logged, make_world, paid, post_until_tried, rows_of)
from unpaidkit import Crash

FIXTURES = Path(__file__).parent / "fixtures"


def _real_upload_reel():
    from autoclip.post import instagram

    return instagram.upload_reel


REAL_UPLOAD_REEL = _real_upload_reel()  # taken before any world puts its fake driver in its place


@pytest.fixture
def w(make_env, monkeypatch, tmp_path):
    return make_world(make_env, monkeypatch, tmp_path)


def check_typed(rec: dict, platform: str, caption: str = CAPTION, title: str = TITLE) -> None:
    assert rec["platform"] == platform
    assert rec["text"] == caption
    if platform == "youtube":
        assert rec["title"] == title


# ---------------------------------------------------------------------------------------------------------------- EC1
@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_the_brief_caption_reaches_the_site_unchanged(w, platform):
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    tries = post_until_tried(w, cid)
    assert len(tries) == 1, f"not posted: {logged(w)[-1500:]}"
    check_typed(tries[0], platform)
    assert w.rows("SELECT status FROM clips WHERE id=?", (cid,))[0][0] == "posted"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_crlf_and_outer_white_space(w, platform):
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, "\r\n  \n" + CAPTION.replace("\n", "\r\n") + "  \r\n\r\n", TITLE)
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)
    check_typed(post_until_tried(w, cid)[0], platform)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_repeats_blank_lines_and_casing_are_the_writers(w, platform):
    """A mention written twice, two blank lines, a lower case tag and a last word the bot would call dangling."""
    text = ("@callofduty drops you in. Would you stay?\n\n\nThanks @CallOfDuty for the run, and\n\n"
            "#ad\n#DMZ #dmz #MW4DMZ")
    cid = paid(w, platform=platform, tags=["#Ad"])
    try:
        ec().set(w.conn, cid, text, "Stay or go and")
    except ValueError:
        pytest.fail("nothing in EC2 refuses this caption")
    tries = post_until_tried(w, cid)
    check_typed(tries[0], platform, text, "Stay or go and")


def test_ec1_a_second_text_replaces_the_first(w):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION.replace("#MW4DMZ ", ""), "Old title")
    ec().set(w.conn, cid, CAPTION, TITLE)
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)
    check_typed(post_until_tried(w, cid)[0], "instagram")


def test_ec1_only_the_clip_with_an_exact_caption_gets_it(w):
    first = paid(w, "first", tags=["#Ad"])
    second = paid(w, "second", platform="youtube", tags=["#Ad"])
    ec().set(w.conn, first, CAPTION, TITLE)
    assert ec().get(w.conn, second) is None
    other = post_until_tried(w, second)[0]
    assert "exfil" not in other["text"] and other["title"] != TITLE
    check_typed(post_until_tried(w, first)[0], "instagram")


def test_ec1_clear_gives_the_clip_back_to_the_bot(w):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    ec().clear(w.conn, cid)
    assert ec().get(w.conn, cid) is None
    text = post_until_tried(w, cid)[0]["text"]
    assert text != CAPTION and "exfil" not in text and MENTION in text


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_after_a_failed_try_and_a_restart(w, platform):
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    w.site.script = {ACCOUNT_OF[platform]: ["fail"]}
    post_until_tried(w, cid)
    w.restart()
    w.run(30, stages=("recheck", "post"))
    tries = w.tries(cid)
    assert len(tries) == 2
    for t in tries:
        check_typed(t, platform)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("accident", ["unknown_live", "crash_after"])
def test_ec1_the_later_check_looks_for_the_exact_text(w, platform, accident):
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    w.site.script = {ACCOUNT_OF[platform]: [accident]}
    try:
        post_until_tried(w, cid)
    except Crash:
        w.restart()
        w.recover()
    w.run(4, stages=("recheck", "post"))
    assert w.site.looked_for, "the profile was never read"
    wanted = TITLE if platform == "youtube" else CAPTION
    assert {x["wanted"] for x in w.site.looked_for} == {wanted}
    assert len(w.tries(cid)) == 1
    assert [r[0] for r in w.rows("SELECT status FROM posts WHERE clip_id=?", (cid,))] == ["published"]


def test_ec1_it_is_stored_in_the_database(w, tmp_path):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    copy = sqlite3.connect(str(tmp_path / "copy.db"))
    w.conn.backup(copy)
    copy.row_factory = sqlite3.Row
    assert tuple(ec().get(copy, cid)) == (CAPTION, TITLE)
    copy.close()
    w.restart()
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_a_database_from_before_exact_captions(w, platform):
    """The same rows in the tables the bot had before (fixtures/exact_caption_old_schema.sql), then the new code."""
    from autoclip import db

    cid = paid(w, platform=platform)
    kept = {t: [tuple(r) for r in w.conn.execute(f"SELECT * FROM {t}").fetchall()]
            for t in ("campaigns", "sources", "clips", "kv")}
    columns = {t: [d[0] for d in w.conn.execute(f"SELECT * FROM {t} LIMIT 0").description] for t in kept}
    w.conn.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(w.cfg.db_path) + suffix).unlink(missing_ok=True)
    old = sqlite3.connect(str(w.cfg.db_path))
    old.executescript((FIXTURES / "exact_caption_old_schema.sql").read_text(encoding="utf-8"))
    old_clip_cols = {d[0] for d in old.execute("SELECT * FROM clips LIMIT 0").description}
    assert "job_id" not in old_clip_cols and "clip_index" not in old_clip_cols
    for t, rows in kept.items():
        old_t_cols = {d[0] for d in old.execute(f"SELECT * FROM {t} LIMIT 0").description}
        idx_cols = [(i, c) for i, c in enumerate(columns[t]) if c in old_t_cols]
        col_names = [c for _i, c in idx_cols]
        trimmed_rows = [tuple(r[i] for i, _c in idx_cols) for r in rows]
        marks = ",".join("?" * len(col_names))
        old.executemany(f"INSERT INTO {t}({','.join(col_names)}) VALUES({marks})", trimmed_rows)
    old.commit()
    old.close()
    w.env.conn = w.env.seed.conn = db.connect(w.cfg)

    assert ec().get(w.conn, cid) is None
    ec().set(w.conn, cid, CAPTION, TITLE)
    check_typed(post_until_tried(w, cid)[0], platform)


@pytest.mark.parametrize("exact", [True, False])
def test_ec1_the_audit_of_ready_clips_leaves_it_alone(w, exact):
    """The later audit must not hold the clip back for the disclosure tags the text rightly leaves out (EC1, EC4)."""
    from autoclip import compliance

    cid = paid(w)
    if exact:
        ec().set(w.conn, cid, CAPTION, TITLE)
    out = compliance.quarantine_noncompliant_ready_clips(w.conn, w.cfg)
    assert out["quarantined"] == 0, out["items"]


# ---------------------------------------------------------------------------------------------------------------- EC2
def refused(w, cid, caption=CAPTION, title=TITLE) -> None:
    module = ec()
    before = rows_of(w.conn)
    with pytest.raises(ValueError) as e:
        module.set(w.conn, cid, caption, title)
    assert str(e.value).strip(), "a refusal gives a reason"
    assert rows_of(w.conn) == before


def sized(n: int) -> str:
    """A caption of exactly n characters that holds everything the campaign asks."""
    tail = " @callofduty\n\n#Ad"
    body = ("Every fight is a real decision. " * 200)[: n - len(tail) - 1].rstrip().ljust(n - len(tail) - 1, "x") + "."
    out = body + tail
    assert len(out) == n
    return out


@pytest.mark.parametrize("what", [
    "mention gone", "mention longer", "mention dotted", "no disclosure", "adventure is not ad", "ads is not ad",
    "outside tag gone", "outside tag longer", "banned", "banned other case", "empty caption", "blank caption",
    "empty title", "blank title", "caption 2201", "title 70",
])
def test_ec2_refused_at_the_door(w, what):
    cid = paid(w, tags=DISCLOSURE + ["#MW4DMZ"])
    good = CAPTION
    caption, title = {
        "mention gone": (good.replace("@callofduty ", ""), TITLE),
        "mention longer": (good.replace("@callofduty", "@callofduty2"), TITLE),
        "mention dotted": (good.replace("@callofduty", "@callofduty.fans"), TITLE),
        "no disclosure": (good.replace("#Ad\n", ""), TITLE),
        "adventure is not ad": (good.replace("#Ad\n", "#Adventure\n"), TITLE),
        "ads is not ad": (good.replace("#Ad\n", "#Ads #Sponsoredpost\n"), TITLE),
        "outside tag gone": (good.replace("#MW4DMZ ", ""), TITLE),
        "outside tag longer": (good.replace("#MW4DMZ", "#MW4DMZclips"), TITLE),
        "banned": (good + " #fyp", TITLE),
        "banned other case": (good + " #Reels", TITLE),
        "empty caption": ("", TITLE),
        "blank caption": (" \r\n\n ", TITLE),
        "empty title": (good, ""),
        "blank title": (good, "   "),
        "caption 2201": (sized(2201), TITLE),
        "title 70": (good, "x" * 70),
    }[what]
    if what == "caption 2201":
        change_campaign(w, cid, required_tags=list(DISCLOSURE))
    refused(w, cid, caption, title)
    assert ec().get(w.conn, cid) is None


def test_ec2_a_refusal_keeps_what_was_stored(w):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    refused(w, cid, CAPTION.replace("#Ad\n", ""), "Another title")
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec2_the_longest_caption_and_title_are_taken_and_go_out_whole(w, platform):
    cid = paid(w, platform=platform)
    text, title = sized(2200), "T" * 69
    ec().set(w.conn, cid, text + "\r\n", title)
    check_typed(post_until_tried(w, cid)[0], platform, text, title)


@pytest.mark.parametrize("tag", ["#Ad", "#ad", "#AD", "#Advertisement", "#sponsored"])
def test_ec2_any_one_way_of_saying_it_is_enough(w, tag):
    cid = paid(w)
    text = CAPTION.replace("#Ad\n", tag + "\n").replace("@callofduty", "@CallOfDuty")
    ec().set(w.conn, cid, text, TITLE)
    check_typed(post_until_tried(w, cid)[0], "instagram", text)


@pytest.mark.parametrize("listed,written", [
    (["#Sponsored"], "#Ad"),
    (["#Sponsored"], "#Advertisement"),
    (["#Ad"], "#Sponsored"),
    (["#Advertisement", "#Sponsored"], "#Ad"),
])
def test_ec2_a_disclosure_the_campaign_does_not_list_is_not_enough(w, listed, written):
    """R1: the caption needs one of the disclosure tags this campaign lists."""
    cid = paid(w, tags=listed)
    refused(w, cid, CAPTION.replace("#Ad\n", written + "\n"))
    assert ec().get(w.conn, cid) is None


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("listed,written", [
    (["#Sponsored"], "#sponsored"),
    (["#Advertisement", "#Sponsored"], "#Sponsored"),
    (["#Advertisement", "#Sponsored"], "#ADVERTISEMENT"),
])
def test_ec2_one_of_the_listed_disclosures_is_enough(w, platform, listed, written):
    cid = paid(w, platform=platform, tags=listed)
    text = CAPTION.replace("#Ad\n", written + "\n")
    ec().set(w.conn, cid, text, TITLE)
    check_typed(post_until_tried(w, cid)[0], platform, text)


def test_ec3_the_campaign_narrows_which_disclosure_counts(w, caplog):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    change_campaign(w, cid, required_tags=["#Sponsored"])
    never_goes_out(w, cid, caplog, "sponsored", "disclos")


# ---------------------------------------------------------------------------------------- EC2, R5: already posted
def post_row(w, cid: str, status: str) -> None:
    path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    w.env.seed.post("ig1", w.now - timedelta(hours=2), platform="instagram", campaign_id="cod-instagram",
                    video_path=path, key=f"r5-{cid}-{status}", status=status)
    assert [r[0] for r in w.rows("SELECT status FROM posts WHERE clip_id=?", (cid,))] == [status]
    assert w.rows("SELECT status FROM clips WHERE id=?", (cid,))[0][0] == "ready"


@pytest.mark.parametrize("status", ["published", "pending", "unknown", "submitted"])
def test_ec2_a_clip_with_a_post_that_may_be_live_is_refused(w, status):
    cid = paid(w)
    post_row(w, cid, status)
    refused(w, cid)
    assert ec().get(w.conn, cid) is None


def test_ec2_a_clip_whose_post_surely_failed_is_taken(w):
    cid = paid(w)
    post_row(w, cid, "failed")
    ec().set(w.conn, cid, CAPTION, TITLE)
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec2_after_an_upload_with_no_answer_the_text_can_not_be_replaced(w, platform):
    cid = paid(w, platform=platform)
    w.site.script = {ACCOUNT_OF[platform]: ["unknown_live"]}
    assert post_until_tried(w, cid)
    refused(w, cid)


# ------------------------------------------------------------------------------------ EC2, R6: punctuation after
@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("mark", [".", ",", ":", "!", "?"])
def test_ec2_a_mention_or_tag_before_punctuation_counts(w, platform, mark):
    cid = paid(w, platform=platform, tags=["#Ad", "#MW4DMZ"])
    text = f"Would you stay in the raid with @callofduty{mark} Tell us.\n\n#Ad{mark}\nPlayed in #MW4DMZ{mark}"
    try:
        ec().set(w.conn, cid, text, TITLE)
    except ValueError as e:
        pytest.fail(f"refused {text!r}: {e}")
    tries = post_until_tried(w, cid)
    assert tries, f"accepted and then never posted: {logged(w)[-1500:]}"
    check_typed(tries[0], platform, text)


@pytest.mark.parametrize("wrong", ["@callofduty2.", "@callofduty_.", "@callofduty.fans."])
def test_ec2_another_name_before_punctuation_does_not_count(w, wrong):
    cid = paid(w)
    refused(w, cid, CAPTION.replace("@callofduty", wrong))


# ------------------------------------------------------------------------- EC1, R3: what the site's editor is typed
class Anything:
    """A page object that accepts any call: a locator, a handle, a mouse."""

    def __getattr__(self, name):
        return lambda *a, **k: self

    first = property(lambda self: self)

    def __bool__(self):
        return True


class Editor(Anything):
    """A contenteditable box as far as typing goes: keys add text, select all and delete empty it."""

    def __init__(self):
        self.text = ""
        self.selected = False
        self.keyboard = self
        self.mouse = Anything()

    def type(self, s, **_k):
        self.text, self.selected = ("" if self.selected else self.text) + s, False

    insert_text = type

    def press(self, key, **_k):
        if key.endswith("+A") or key.endswith("+a"):
            self.selected = True
        elif key in ("Delete", "Backspace"):
            self.text, self.selected = ("" if self.selected else self.text[:-1]), False
        elif key.endswith("Enter"):
            self.type("\n")

    def fill(self, s, **_k):
        self.text = s

    def inner_text(self, *a, **k):
        return self.text

    text_content = input_value = inner_text

    def evaluate(self, *a, **k):
        return True

    def count(self):
        return 0

    def bounding_box(self, *a, **k):
        return {"x": 10.0, "y": 10.0, "width": 100.0, "height": 20.0}


def without_editor_spaces(text: str) -> str:
    """R3: spaces before a line break or at the very end are not a change. Everything else is."""
    return re.sub("[ \u00a0]+(?=\n|$)", "", text)


class Typed(Exception):
    pass


def typed_into_instagram(monkeypatch, caption: str, how: dict) -> str:
    """The real upload driver, its navigation steps skipped, up to the moment the caption stands in the editor.
    `how` is whatever else the poster told the driver about this post."""
    from autoclip.post import browser as B
    from autoclip.post import instagram

    page = Editor()
    seen: list[str] = []

    def evidence(_page, _dir, label, *a, **k):
        if label == "caption-typed":
            seen.append(page.text)
            raise Typed

    for name in ("_logged_in", "_open_create_and_select", "_advance_to_caption"):
        monkeypatch.setattr(instagram, name, lambda *a, **k: None)
    monkeypatch.setattr(instagram, "_identity", lambda *a, **k: ("1", "ig1.clips"))
    monkeypatch.setattr(instagram, "_expect", lambda: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(B, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr(B, "save_evidence", evidence)
    page.get_by_role = lambda *a, **k: SimpleNamespace(locator=lambda *a, **k: page)
    with pytest.raises(Typed):
        REAL_UPLOAD_REEL(None, page, video=Path("clip.mp4"), caption=caption, cover=None,
                         expected_handle="ig1.clips", evidence_dir=None, mark_unknown=lambda: None, **how)
    return seen[0]


TYPED = [CAPTION, "Two blank lines stay. @callofduty\n\n\n#Ad\n#DMZ #MW4DMZ", "@callofduty\n#Ad #dmz"]


@pytest.mark.parametrize("text", TYPED)
def test_ec1_the_instagram_editor_receives_the_caption(w, monkeypatch, text):
    from autoclip.post import instagram

    told: list[dict] = []

    def driver(ctx, page, **kw):
        told.append({k: v for k, v in kw.items() if k not in
                     ("video", "caption", "cover", "expected_handle", "evidence_dir", "mark_unknown")})
        return w.site.upload_reel(ctx, page, **kw)

    monkeypatch.setattr(instagram, "upload_reel", driver)
    cid = paid(w)
    ec().set(w.conn, cid, text, TITLE)
    sent = post_until_tried(w, cid)[0]["text"]
    assert sent == text
    got = typed_into_instagram(monkeypatch, sent, told[0])
    assert without_editor_spaces(got) == text, repr(got)


@pytest.mark.parametrize("text", TYPED)
def test_ec1_the_youtube_description_box_receives_the_caption(w, text):
    from autoclip.post import youtube

    cid = paid(w, platform="youtube")
    ec().set(w.conn, cid, text, TITLE)
    sent = post_until_tried(w, cid)[0]["text"]
    page = Editor()
    page.locator = lambda *a, **k: page
    youtube._fill_editable(page, "#description", sent)
    assert without_editor_spaces(page.text) == text, repr(page.text)


def test_ec2_a_campaign_that_asks_for_no_disclosure_and_a_tag_that_only_looks_banned(w):
    cid = paid(w, tags=[])
    text = CAPTION.replace("#Ad\n", "") + " #viralmoment"
    ec().set(w.conn, cid, text, TITLE)
    assert not post_until_tried(w, cid)
    assert ec().get(w.conn, cid) == (text, TITLE)
    assert "needs a disclosure hashtag" in logged(w)
    yt_cid = paid(w, name="yt-lookalike", platform="youtube", tags=[])
    ec().set(w.conn, yt_cid, text, TITLE)
    check_typed(post_until_tried(w, yt_cid)[0], "youtube", text, TITLE)


def test_ec2_a_clip_that_does_not_exist(w):
    paid(w)
    refused(w, "no-such-clip")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec2_a_posted_clip(w, platform):
    paid(w, platform=platform)
    old = w.already_posted(ACCOUNT_OF[platform])
    change_campaign(w, old, required_tags=["#Ad"], required_mentions=[MENTION])
    refused(w, old)


def test_ec2_a_clip_marked_posted_is_refused_even_without_a_post_row(w):
    cid = paid(w)
    w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    w.conn.commit()
    refused(w, cid)


def test_ec2_a_clip_the_bot_just_posted(w):
    cid = paid(w)
    assert post_until_tried(w, cid)
    refused(w, cid)


@pytest.mark.parametrize("before_paid", [False, True])
def test_ec2_an_unpaid_or_warm_up_clip(w, before_paid):
    w.add_unpaid("warm", "ig1", before_paid=before_paid)
    refused(w, "warm")


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("text", [
    "What are you waiting for\n@callofduty #Ad",
    "Watch what he walked right into\n@callofduty #Ad",
    "You will not believe what happened in\n@callofduty #Ad",
    "Save this before you start a\n@callofduty #Ad",
    "Two spaces  right inside the line\n@callofduty #Ad",
    "The streamer explains that the loot is gone and @callofduty\n\n#Ad",
    "Stay or go? @callofduty   \n\n#Ad",
])
def test_ec2_a_text_a_clean_up_might_change_is_accepted_and_goes_out_unchanged(w, platform, text):
    cid = paid(w, platform=platform)
    module = ec()
    module.set(w.conn, cid, text, TITLE)
    tries = post_until_tried(w, cid)
    assert tries, f"accepted and then never posted: {logged(w)[-1500:]}"
    check_typed(tries[0], platform, text.replace("\r\n", "\n").strip())


@pytest.mark.parametrize(
    "text",
    [
        "Loved every second of this <3\n@callofduty #Ad",
        "Keep going -> to the final round\n@callofduty #Ad",
    ],
)
def test_ec2_angle_brackets_accepted_when_clip_cannot_go_to_youtube(w, text):
    cid = paid(w, platform="instagram", platforms=["instagram"])
    ec().set(w.conn, cid, text, TITLE)
    tries = post_until_tried(w, cid)
    assert tries, f"accepted and then never posted: {logged(w)[-1500:]}"
    check_typed(tries[0], "instagram", text)


@pytest.mark.parametrize("clip_platform,camp_platforms", [
    ("youtube", ["youtube"]),
    ("youtube", ["instagram", "youtube"]),
    ("instagram", ["instagram", "youtube"]),
])
@pytest.mark.parametrize(
    "text",
    [
        "Loved every second of this <3\n@callofduty #Ad",
        "Keep going -> to the final round\n@callofduty #Ad",
    ],
)
def test_ec2_angle_brackets_refused_whenever_clip_may_go_to_youtube(w, clip_platform, camp_platforms, text):
    cid = paid(w, platform=clip_platform, platforms=camp_platforms)
    ec().set(w.conn, cid, CAPTION, TITLE)
    before = rows_of(w.conn)
    with pytest.raises(ValueError) as info:
        ec().set(w.conn, cid, text, TITLE)
    msg = str(info.value).strip()
    assert len(msg) >= 5, f"expected clear refusal reason, got {msg!r}"
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)
    assert rows_of(w.conn) == before


# ---------------------------------------------------------------------------------------------------------------- EC3
def never_goes_out(w, cid, caplog, *needles) -> None:
    w.run(48, stages=("recheck", "post"))
    w.restart()
    w.run(8, stages=("recheck", "post"))
    assert w.tries(cid) == [], f"posted all the same: {w.tries(cid)[0]['text']!r}"
    said = logged(w)
    assert any(n in said for n in needles), f"the reason {needles} was not logged:\n{said[-2000:]}"


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("change,needles", [
    (dict(required_tags=DISCLOSURE + ["#newpartner"]), ("newpartner",)),
    (dict(required_mentions=[MENTION, "@newfriend"]), ("newfriend",)),
])
def test_ec3_a_new_requirement_after_storing(w, caplog, platform, change, needles):
    cid = paid(w, platform=platform)
    ec().set(w.conn, cid, CAPTION, TITLE)
    change_campaign(w, cid, **change)
    never_goes_out(w, cid, caplog, *needles)


def test_ec3_a_disclosure_demanded_after_storing(w, caplog):
    cid = paid(w, tags=[])
    ec().set(w.conn, cid, CAPTION.replace("#Ad\n", ""), TITLE)
    change_campaign(w, cid, required_tags=["#Sponsored"])
    never_goes_out(w, cid, caplog, "sponsored", "#ad", "disclos")


def test_ec3_a_tag_the_member_page_demands_after_storing(w, caplog):
    from autoclip import memberrules

    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    memberrules.store(w.conn, camp_of(w, cid).id, "Your post must include #LateRule or it will not be paid.", w.now)
    never_goes_out(w, cid, caplog, "laterule")


def test_ec3_a_tag_banned_after_storing(w, caplog, monkeypatch):
    from autoclip import config
    from loopkit import _patch_everywhere

    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    _patch_everywhere(monkeypatch, config.BANNED_HASHTAGS, frozenset(config.BANNED_HASHTAGS | {"#extractionshooter"}))
    never_goes_out(w, cid, caplog, "extractionshooter", "banned")


def test_ec3_checked_again_before_the_second_try(w, caplog):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    w.site.script = {"ig1": ["fail"]}
    post_until_tried(w, cid)
    change_campaign(w, cid, required_mentions=[MENTION, "@newfriend"])
    w.run(30, stages=("recheck", "post"))
    assert [t["text"] for t in w.tries(cid)] == [CAPTION]
    assert w.live(cid) == []
    assert "newfriend" in logged(w, caplog)


def test_ec3_a_new_requirement_the_text_already_meets(w):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    change_campaign(w, cid, required_tags=DISCLOSURE + ["#DMZ"])
    check_typed(post_until_tried(w, cid)[0], "instagram")


def test_ec3_the_later_check_still_looks_for_what_was_posted(w):
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    w.site.script = {"ig1": ["unknown_live"]}
    post_until_tried(w, cid)
    change_campaign(w, cid, required_mentions=[MENTION, "@newfriend"])
    w.run(4, stages=("recheck", "post"))
    assert {x["wanted"] for x in w.site.looked_for} == {CAPTION}


# ---------------------------------------------------------------------------------------------------------------- EC5
@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("stop", ["nothing", "pause", "account stopped", "too short", "site refuses the campaign", "hook used"])
def test_ec5_the_other_checks_hold_an_exact_caption_too(w, platform, stop):
    cid = paid(w, platform=platform, hook=HOOKS[0])
    ec().set(w.conn, cid, CAPTION, TITLE)
    acct = ACCOUNT_OF[platform]
    if stop == "nothing":  # the control: without a reason to hold it, this very clip goes out
        check_typed(post_until_tried(w, cid)[0], platform)
        return
    if stop == "pause":
        w.env.touch_pause()
    elif stop == "account stopped":
        w.block_account(acct)
    elif stop == "too short":
        change_campaign(w, cid, min_length_s=60.0)
    elif stop == "site refuses the campaign":
        from autoclip import db

        db.kv_set(w.conn, f"requires_sound:{camp_of(w, cid).id}", w.now.isoformat())
    else:
        w.already_posted(acct, days_ago=2, hook=HOOKS[0])
    w.run(20, stages=("post",))
    assert w.tries(cid) == []


def test_ec5_one_post_per_slot(w):
    a, b = paid(w, "a"), paid(w, "b")
    for cid in (a, b):
        ec().set(w.conn, cid, CAPTION, TITLE)
    w.tick(("post",))
    w.tick(("post",))
    assert len(w.site.attempts) <= 1
    w.run(48, stages=("post",))
    assert len(w.tries(a)) == 1 and len(w.tries(b)) == 1
    assert abs(w.tries(a)[0]["at"] - w.tries(b)[0]["at"]) >= timedelta(hours=1)


# ---------------------------------------------------------------------------------------------------------------- command
def run_cli(*argv) -> int:
    from autoclip import cli

    try:
        return cli.main(list(argv))
    except SystemExit as e:
        return int(e.code or 0) if not isinstance(e.code, str) else 1


@pytest.mark.parametrize("platform", PLATFORMS)
def test_ec1_command_stores_a_file_shows_it_and_it_is_what_goes_out(w, tmp_path, capsys, platform):
    ec()
    cid = paid(w, platform=platform)
    f = tmp_path / "caption.txt"
    f.write_bytes((CAPTION.replace("\n", "\r\n") + "\r\n").encode("utf-8"))
    assert run_cli("exact-caption", cid, "--file", str(f), "--title", TITLE) == 0
    assert tuple(ec().get(w.conn, cid)) == (CAPTION, TITLE)
    capsys.readouterr()
    before = rows_of(w.conn)
    assert run_cli("exact-caption", cid, "--show") == 0
    shown = capsys.readouterr().out.replace("\r\n", "\n")
    assert CAPTION in shown and TITLE in shown
    assert rows_of(w.conn) == before and w.site.attempts == []
    check_typed(post_until_tried(w, cid)[0], platform)


def test_ec1_command_clear(w, tmp_path):
    ec()
    cid = paid(w)
    ec().set(w.conn, cid, CAPTION, TITLE)
    assert run_cli("exact-caption", cid, "--clear") == 0
    assert ec().get(w.conn, cid) is None


def test_ec2_command_refuses_says_why_and_changes_nothing(w, tmp_path, capsys, caplog):
    ec()
    cid = paid(w)
    f = tmp_path / "caption.txt"
    f.write_text(CAPTION.replace("@callofduty ", ""), encoding="utf-8")
    before = rows_of(w.conn)
    capsys.readouterr()
    assert run_cli("exact-caption", cid, "--file", str(f), "--title", TITLE) != 0
    out = capsys.readouterr()
    said = (out.out + out.err).lower()
    assert "callofduty" in said or "mention" in said, said
    assert rows_of(w.conn) == before
    assert ec().get(w.conn, cid) is None
