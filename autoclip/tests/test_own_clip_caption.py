"""Own clips through the app bridge, from AH4, AH5, AH15, EC1 to EC5 and UC1 to UC8."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st

import ab_editable_kit
import apphookkit

pytestmark = pytest.mark.allow_ffmpeg
from exactkit import logged, post_until_tried, rows_of
from unpaidkit import LICENCE, VISIBLE, World, account


ACCOUNTS = {"instagram": "ig1", "youtube": "yt1", "tiktok": "tt1"}
FIRST = ("The first cut", "First pass through the kitchen.\n#Countertop")
SECOND = ("Café cut, take two!", "Café after closing.\n\nKeep this line here.\n#NightShift")
ORIGINAL_TITLE = "Kitchen tour as queued"


def make_world(make_env, monkeypatch, tmp_path, *, name="home"):
    accounts = [account(acct, platform) for platform, acct in ACCOUNTS.items()]
    accounts.append(account("ig2", "instagram"))
    world = World(make_env, monkeypatch, tmp_path, accounts, name=name, fake_desk=False)

    # Instagram and TikTok have one text field. Only YouTube's uploader takes a title.
    from autoclip.post import browser, tiktok

    def upload_video(ctx, page, *, video_path, caption, mark_unknown, **kwargs):
        record = {
            "account": page.account,
            "platform": "tiktok",
            "sha": hashlib.sha256(video_path.read_bytes()).hexdigest(),
            "text": caption,
            "title": None,
        }
        world.site.attempts.append(record)
        mark_unknown()
        post_id = "7400000000000001234"
        return browser.Outcome(
            post_id=post_id,
            post_url=f"https://www.tiktok.com/@tt1.clips/video/{post_id}",
            notes=[],
        )

    monkeypatch.setattr(tiktok, "upload_video", upload_video)
    return world


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    w = make_world(make_env, monkeypatch, tmp_path)
    try:
        yield w
    finally:
        w.conn.close()


def bridge(capsys, verb, *args):
    from autoclip import cli

    capsys.readouterr()
    exit_code = cli.main(["app", verb, *args])
    output = capsys.readouterr()
    assert exit_code == 0, (verb, args, exit_code, output)
    return json.loads(output.out)


_PATTERNS = {"tour": "bars_a", "alley": "bars_b", "market": "bars_c"}
_VIDEO_BYTES: dict[str, bytes] = {}


def real_video(w, name: str) -> Path:
    pat = _PATTERNS.get(name, "bars_a")
    dest = w.dir / f"{name}.mp4"
    if pat not in _VIDEO_BYTES:
        ab_editable_kit.make_real_mp4(dest, duration_s=15, width=720, height=1280, pattern=pat)
        _VIDEO_BYTES[pat] = dest.read_bytes()
    else:
        dest.write_bytes(_VIDEO_BYTES[pat])
    return dest


def queue(w, capsys, *, name="tour", acct="yt1", title=ORIGINAL_TITLE, path=None):
    path = path if path is not None else real_video(w, name)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix(".evidence.json").write_text(
        json.dumps({"clip_sha256": digest, "layers": VISIBLE}), encoding="utf-8"
    )
    result = bridge(capsys, "clip-queue", "--file", str(path), "--account", acct, "--title", title)
    assert result["ok"] is True, result
    assert (result["account"], result["platform"], result["unpaid"]) == (acct, w.platforms[acct], True)
    cid = str(result["clip_id"])
    assert w.rows("SELECT campaign_id FROM clips WHERE id=?", (cid,)) == [("unpaid",)]
    w.names[digest] = cid
    return cid


def read(capsys, cid):
    return bridge(capsys, "caption-get", "--id", cid)


def set_text(capsys, cid, pair):
    title, caption = pair
    return bridge(capsys, "caption-set", "--id", cid, "--title", title, "--caption", caption)


def clear(capsys, cid):
    return bridge(capsys, "caption-set", "--id", cid, "--clear")


def text_of(payload):
    assert payload["ok"] is True, payload
    return payload["title"], payload["caption"]


def assert_text(payload, cid, pair, *, exact):
    assert str(payload["clip_id"]) == cid, payload
    assert text_of(payload) == pair
    assert payload["exact"] is exact, payload


def edit(capsys, cid, pair, *, expected=None):
    if expected is None:
        expected = pair
    assert_text(set_text(capsys, cid, pair), cid, expected, exact=True)
    assert_text(read(capsys, cid), cid, expected, exact=True)


def assert_refused(payload, code, *, request):
    assert (payload["ok"], payload.get("code")) == (False, code), (request, payload)
    assert isinstance(payload.get("error"), str) and payload["error"].strip(), payload


def wait_for_upload(w, cid, acct, pair):
    attempts = post_until_tried(w, cid)
    assert attempts, f"{acct} received no upload. Expected {pair!r}. Posting log:\n{logged(w)}"


def assert_upload(w, cid, acct, pair, *, index=0):
    attempts = w.tries(cid)
    assert len(attempts) == index + 1, attempts
    got = attempts[index]
    platform = w.platforms[acct]
    expected = (acct, platform, pair[1], pair[0] if platform == "youtube" else None)
    assert (got["account"], got["platform"], got["text"], got["title"]) == expected


@pytest.mark.parametrize("platform", ACCOUNTS)
def test_two_edits_reach_the_platform_verbatim(world, capsys, platform):
    acct = ACCOUNTS[platform]
    cid = queue(world, capsys, acct=acct)
    assert read(capsys, cid)["platform"] == platform
    edit(capsys, cid, FIRST)
    edit(capsys, cid, SECOND)

    wait_for_upload(world, cid, acct, SECOND)
    assert_upload(world, cid, acct, SECOND)


def test_clear_restores_the_first_text_even_after_two_edits(world, capsys):
    cid = queue(world, capsys)
    original = read(capsys, cid)
    assert original["title"] == ORIGINAL_TITLE
    assert original["exact"] is False

    edit(capsys, cid, FIRST)
    edit(capsys, cid, SECOND)
    assert clear(capsys, cid) == original
    assert read(capsys, cid) == original
    assert clear(capsys, cid) == original
    assert read(capsys, cid) == original

    assert post_until_tried(world, cid)
    assert_upload(world, cid, "yt1", text_of(original))


def test_edit_and_clear_only_touch_the_addressed_clip(world, capsys):
    shared = real_video(world, "alley")
    first = queue(world, capsys, acct="ig1", title="The alley", path=shared)
    second = queue(world, capsys, acct="ig1", name="market", title="The market")
    third = queue(world, capsys, acct="ig2", title="The alley from another account", path=shared)
    originals = {cid: read(capsys, cid) for cid in (first, second, third)}
    assert len(originals) == 3

    edit(capsys, first, FIRST)
    assert read(capsys, second) == originals[second]
    assert read(capsys, third) == originals[third]
    edit(capsys, third, SECOND)
    assert_text(read(capsys, first), first, FIRST, exact=True)
    assert read(capsys, second) == originals[second]
    assert clear(capsys, first) == originals[first]
    assert read(capsys, first) == originals[first]
    assert read(capsys, second) == originals[second]
    assert_text(read(capsys, third), third, SECOND, exact=True)


def test_older_clip_recovers_its_original_title_caption_and_hashtags(world, capsys):
    # Without a typed text, the YouTube title is made from the first caption
    # line, caption-get shows that title, --clear restores exactly what was
    # shown before the first edit, and the post uploads that exact title.
    old_title = "A morning at the stove"
    old_body = "Heat the pan first.\n\n" + LICENCE
    tags = ["#Kitchen", "#CastIron"]
    old = world.add_unpaid("legacy", "yt1", caption=old_body, tags=tags, title=old_title)
    world.restart()
    original = read(capsys, old.id)
    shown_title, caption = text_of(original)
    assert shown_title == "Heat the pan first."
    assert caption.startswith(old_body)
    assert caption[len(old_body):].split() == tags
    assert original["exact"] is False

    edit(capsys, old.id, ("Faster version", f"Wait for the sizzle.\n{LICENCE}\n#Sear"))
    edit(capsys, old.id, ("Second version", f"Turn over once.\n{LICENCE}"))
    world.restart()
    assert clear(capsys, old.id) == original
    assert read(capsys, old.id) == original
    assert post_until_tried(world, old.id)
    assert_upload(world, old.id, "yt1", (shown_title, caption))
    assert text_of(read(capsys, old.id)) == (shown_title, caption)


def test_licence_must_stay_and_goes_out_once(world, capsys):
    old = world.add_unpaid("licensed", "yt1", caption=f"A kettle boils.\n{LICENCE}", tags=["#Tea"])
    pair = ("Kettle close-up", f"Watch for the steam.\n\n{LICENCE}\n#Kettle")
    edit(capsys, old.id, pair)
    before = rows_of(world.conn)
    for invalid in ("Same footage, no attribution.", f"Watch for the steam.\n{LICENCE[:-1]}"):
        request = ("Revised kettle close-up", invalid)
        assert_refused(set_text(capsys, old.id, request), "invalid_caption", request=request)
        assert_text(read(capsys, old.id), old.id, pair, exact=True)
        assert rows_of(world.conn) == before

    assert post_until_tried(world, old.id)
    assert_upload(world, old.id, "yt1", pair)


@pytest.mark.parametrize("state", ["preparing", "pending", "submitted"])
def test_edit_and_clear_refuse_once_preparation_has_claimed_the_clip(world, capsys, state):
    cid = queue(world, capsys)
    edit(capsys, cid, FIRST)
    if state == "preparing":
        # A worker has marked the clip as posting. There is no post row yet.
        world.conn.execute("UPDATE clips SET status='posting' WHERE id=?", (cid,))
    else:
        # The post row alone is sufficient evidence, even if the clip row lags.
        world.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,?)",
            (cid, "yt1", "youtube", f"existing-{cid}", state),
        )
    world.conn.commit()
    before = rows_of(world.conn)
    assert_refused(set_text(capsys, cid, SECOND), "invalid_caption", request=(state, SECOND))
    assert_refused(clear(capsys, cid), "invalid_caption", request=(state, "--clear"))
    assert_text(read(capsys, cid), cid, FIRST, exact=True)
    assert rows_of(world.conn) == before


@pytest.mark.parametrize("action", ["set", "clear"])
def test_caption_write_waits_for_a_post_that_is_committing(world, capsys, action):
    cid = queue(world, capsys)
    edit(capsys, cid, FIRST)
    reserved, call_started = threading.Event(), threading.Event()

    def reserve_post():
        with sqlite3.connect(world.cfg.db_path, timeout=5) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,?)",
                (cid, "yt1", "youtube", f"racing-{cid}", "pending"),
            )
            reserved.set()
            assert call_started.wait(5)
            # Let the bridge encounter the held write transaction before it commits.
            threading.Event().wait(0.3)

    with ThreadPoolExecutor(max_workers=1) as executor:
        post = executor.submit(reserve_post)
        assert reserved.wait(5)
        call_started.set()
        result = set_text(capsys, cid, SECOND) if action == "set" else clear(capsys, cid)
        post.result(timeout=5)

    assert world.rows("SELECT status FROM posts WHERE clip_id=?", (cid,)) == [("pending",)]
    assert_refused(result, "invalid_caption", request=action)
    assert_text(read(capsys, cid), cid, FIRST, exact=True)

def test_edit_and_clear_refuse_during_the_real_upload(world, capsys):
    cid = queue(world, capsys)
    edit(capsys, cid, FIRST)
    replies = []

    def edit_during_upload(_record):
        replies.extend([set_text(capsys, cid, SECOND), clear(capsys, cid)])

    world.site.on_upload = edit_during_upload
    assert post_until_tried(world, cid)
    assert len(replies) == 2
    assert_refused(replies[0], "invalid_caption", request=SECOND)
    assert_refused(replies[1], "invalid_caption", request="--clear")
    assert_text(read(capsys, cid), cid, FIRST, exact=True)
    assert_upload(world, cid, "yt1", FIRST)


@pytest.mark.parametrize(
    "outcome,status", [("ok", "published"), ("unknown_dead", "unknown"), ("fail", "failed_safe")]
)
def test_edit_and_clear_after_the_upload_outcome(world, capsys, outcome, status):
    cid = queue(world, capsys)
    original = read(capsys, cid)
    edit(capsys, cid, FIRST)
    world.site.script["yt1"] = [outcome]
    assert post_until_tried(world, cid)
    assert_upload(world, cid, "yt1", FIRST)
    assert world.rows("SELECT status FROM posts WHERE clip_id=?", (cid,)) == [(status,)]
    world.restart()

    if status == "failed_safe":
        edit(capsys, cid, SECOND)
        assert clear(capsys, cid) == original
        assert read(capsys, cid) == original
        edit(capsys, cid, SECOND)
        world.run(72, stages=("post",))
        assert_upload(world, cid, "yt1", SECOND, index=1)
        assert len(world.live(cid)) == 1
    else:
        before = rows_of(world.conn)
        assert_refused(set_text(capsys, cid, SECOND), "invalid_caption", request=(status, SECOND))
        assert_refused(clear(capsys, cid), "invalid_caption", request=(status, "--clear"))
        assert_text(read(capsys, cid), cid, FIRST, exact=True)
        assert rows_of(world.conn) == before
        world.run(30, stages=("post",))
        assert_upload(world, cid, "yt1", FIRST)


def test_clear_refuses_after_the_original_text_has_been_posted(world, capsys):
    cid = queue(world, capsys)
    original = read(capsys, cid)
    edit(capsys, cid, FIRST)
    assert clear(capsys, cid) == original
    wait_for_upload(world, cid, "yt1", text_of(original))
    assert_upload(world, cid, "yt1", text_of(original))
    assert world.rows("SELECT status FROM posts WHERE clip_id=?", (cid,)) == [("published",)]
    assert_refused(clear(capsys, cid), "invalid_caption", request="--clear after publishing original text")
    assert read(capsys, cid) == original


def test_post_now_honors_pause_dry_run_and_at_most_once(world, capsys):
    cid = queue(world, capsys)
    edit(capsys, cid, SECOND)
    args = ("--clip", cid, "--account", "yt1")
    assert bridge(capsys, "bot-pause", "--reason", "Check the caption")["paused_by_hand"] is True
    assert_refused(bridge(capsys, "post-now", *args), "post_refused", request="post-now while paused")
    assert world.site.attempts == []
    assert_text(read(capsys, cid), cid, SECOND, exact=True)
    assert bridge(capsys, "bot-resume")["was_paused"] is True

    before = rows_of(world.conn)
    dry_run = bridge(capsys, "post-now", *args, "--dry-run")
    assert dry_run["ok"] is True, dry_run
    assert rows_of(world.conn) == before
    assert world.site.attempts == []

    result = bridge(capsys, "post-now", *args)
    assert result["ok"] is True, result
    assert_upload(world, cid, "yt1", SECOND)
    assert_refused(bridge(capsys, "post-now", *args), "already_posted", request="second post-now")
    assert_upload(world, cid, "yt1", SECOND)


@pytest.mark.parametrize("platform", ACCOUNTS)
def test_character_limits_are_inclusive_and_count_unicode_characters(world, capsys, platform):
    acct = ACCOUNTS[platform]
    cid = queue(world, capsys, acct=acct)
    limits = read(capsys, cid)
    assert (limits["title_limit"], limits["caption_limit"], limits["caption_limits"][platform]) == (
        69, 2200, 2200
    )
    title = "é" * 69
    caption = "Café\n\n" + "à" * 2194
    assert (len(title), len(caption)) == (69, 2200)
    edit(capsys, cid, (title, caption))

    before = rows_of(world.conn)
    for request in ((title + "é", caption), (title, caption + "à")):
        assert_refused(set_text(capsys, cid, request), "invalid_caption",
                       request=(len(request[0]), len(request[1])))
        assert_text(read(capsys, cid), cid, (title, caption), exact=True)
        assert rows_of(world.conn) == before

    wait_for_upload(world, cid, acct, (title, caption))
    assert_upload(world, cid, acct, (title, caption))


def test_whitespace_quotes_and_whole_hashtags(world, capsys):
    cid = queue(world, capsys)
    raw = ('  Café "noir" & tea?  ', "  First line.\r\n\r\nSecond  line: 'stay'.\r\n#fypguide!  ")
    normalized = ('Café "noir" & tea?', "First line.\n\nSecond  line: 'stay'.\n#fypguide!")
    edit(capsys, cid, raw, expected=normalized)
    assert post_until_tried(world, cid)
    assert_upload(world, cid, "yt1", normalized)


@pytest.mark.parametrize(
    "pair",
    [
        pytest.param(("", "Whole caption"), id="empty-title"),
        pytest.param(("Whole title", " \r\n "), id="blank-caption"),
        pytest.param(("Bad\x07title", "Whole caption"), id="title-control"),
        pytest.param(("Whole title", "Bad\x1fcaption"), id="caption-control"),
        pytest.param(("Whole title", "Never use #FyP! here."), id="banned-tag"),
    ],
)
def test_invalid_characters_leave_both_fields_alone(world, capsys, pair):
    cid = queue(world, capsys)
    edit(capsys, cid, FIRST)
    before = rows_of(world.conn)
    assert_refused(set_text(capsys, cid, pair), "invalid_caption", request=pair)
    assert_text(read(capsys, cid), cid, FIRST, exact=True)
    assert rows_of(world.conn) == before


def test_identical_edit_survives_a_new_process_and_keeps_the_first_text(world, capsys):
    cid = queue(world, capsys)
    original = read(capsys, cid)
    edit(capsys, cid, SECOND)
    world.restart()
    from_new_process = apphookkit.run_hook(world.env.home, ["caption-get", "--id", cid])
    assert_text(from_new_process, cid, SECOND, exact=True)
    edit(capsys, cid, SECOND)
    assert clear(capsys, cid) == original
    assert read(capsys, cid) == original


def test_paid_exactcaption_entry_point_still_refuses_own_clips(world, capsys):
    from autoclip import exactcaption

    cid = queue(world, capsys)
    original = read(capsys, cid)
    with pytest.raises(ValueError):
        exactcaption.set(world.conn, cid, FIRST[1], FIRST[0])
    assert read(capsys, cid) == original
    edit(capsys, cid, FIRST)


WORDS = st.text(alphabet="abcdefghijklm nopqrstuvwxyzéà", min_size=1, max_size=20)
EDITS = st.tuples(
    st.just("edit"),
    st.tuples(WORDS.map(lambda s: f"Title {s}!"), WORDS.map(lambda s: f"Caption {s}.\n\n#Kitchen")),
)
ACTIONS = st.lists(
    st.one_of(EDITS, st.tuples(st.sampled_from(("clear", "restart", "post")), st.none())),
    min_size=1,
    max_size=14,
)


@seed(20261228)
@settings(max_examples=28, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@example(actions=[("edit", FIRST), ("restart", None), ("clear", None), ("edit", SECOND),
                  ("post", None), ("edit", FIRST), ("restart", None), ("post", None)])
@example(actions=[("edit", FIRST), ("restart", None), ("post", None), ("clear", None)])
@given(actions=ACTIONS)
def test_model_of_edits_clear_restart_and_post(make_env, monkeypatch, tmp_path, capsys, actions):
    # Each Hypothesis example has its own database, files, and upload recorder.
    with monkeypatch.context() as patch:
        name = "model-" + str(len(list(tmp_path.glob("model-*"))))
        w = make_world(make_env, patch, tmp_path, name=name)
        try:
            cid = queue(w, capsys)
            original = text_of(read(capsys, cid))
            current, exact, published = original, False, False
            for action, pair in actions:
                if action == "restart":
                    w.restart()
                elif action == "post":
                    if not published:
                        assert post_until_tried(w, cid), actions
                        published = True
                    else:
                        w.clock.advance(timedelta(days=1))
                        w.tick(("post",))
                    assert_upload(w, cid, "yt1", current)
                else:
                    reply = set_text(capsys, cid, pair) if action == "edit" else clear(capsys, cid)
                    if published:
                        assert_refused(reply, "invalid_caption", request=(action, pair))
                    else:
                        current, exact = (pair, True) if action == "edit" else (original, False)
                        assert_text(reply, cid, current, exact=exact)
                assert_text(read(capsys, cid), cid, current, exact=exact)
                assert len(w.tries(cid)) == int(published)
        finally:
            w.conn.close()


@pytest.mark.parametrize("platform", tuple(ACCOUNTS))
@pytest.mark.parametrize(
    "case,title,body",
    [
        ("ends_with_for", "What are you waiting for", "What are you waiting for"),
        ("ends_with_into", "Look what he ran into", "Watch what he walked right into"),
        ("ends_with_in", "See who just walked in", "You will not believe what happened in"),
        ("ends_with_a", "Start your day with a", "Save this before you pour a"),
        ("double_space_inside", "Two spaces  inside title", "Two spaces  right inside the line"),
    ],
)
def test_ec2_own_clip_typed_text_not_refused_for_cleanup(world, capsys, platform, case, title, body):
    acct = ACCOUNTS[platform]
    cid = queue(world, capsys, acct=acct, name="tour")
    pair = (title, body)
    edit(capsys, cid, pair)
    world.restart()
    assert_text(read(capsys, cid), cid, pair, exact=True)
    assert post_until_tried(world, cid)
    assert_upload(world, cid, acct, pair)


@pytest.mark.parametrize("platform", ("instagram", "tiktok"))
@pytest.mark.parametrize(
    "case,title,body",
    [
        ("heart_lt3", "Made with love", "Loved every second of this <3"),
        ("arrow_gt", "Next step", "Keep going -> to the final round"),
    ],
)
def test_ec2_own_clip_angle_brackets_accepted_off_youtube(world, capsys, platform, case, title, body):
    acct = ACCOUNTS[platform]
    cid = queue(world, capsys, acct=acct, name="tour")
    pair = (title, body)
    edit(capsys, cid, pair)
    assert_text(read(capsys, cid), cid, pair, exact=True)
    assert post_until_tried(world, cid)
    assert_upload(world, cid, acct, pair)


@pytest.mark.parametrize("bad_body", ["Loved every second of this <3", "Keep going -> next round"])
def test_ec2_own_clip_angle_brackets_refused_on_youtube_with_clear_reason(world, capsys, bad_body):
    cid = queue(world, capsys, acct="yt1", name="tour")
    edit(capsys, cid, FIRST)
    before = rows_of(world.conn)
    res = set_text(capsys, cid, ("Valid title", bad_body))
    assert_refused(res, "invalid_caption", request=bad_body)
    assert len(res["error"].strip()) >= 5
    assert_text(read(capsys, cid), cid, FIRST, exact=True)
    assert rows_of(world.conn) == before
