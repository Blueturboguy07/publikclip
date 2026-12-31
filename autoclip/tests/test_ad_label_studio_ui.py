"""DL3/DL4/DL5: YouTube upload checkbox and Studio backfill UI quirks in real headless Chromium.

Every test runs real patchright + headless Chrome against studiokit.LocalStudioServer and checks
only the local server's authoritative state and the database/CLI result.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from autoclip import adlabel, campaignstatus, db, exactcaption, unpaid
from autoclip.post import HANDED_PREFIX, PAID_PROMOTION_PREFIX, post
from autoclip.types import ClipRecord
from conftest import make_campaign
from studiokit import EXPECTED_CHANNEL, OTHER_CHANNEL, LocalStudioServer, patch_studio
from unpaidkit import account

QUIET_NOW = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)


def _yt_account(home: Path, acct_id: str = "yt1", channel_id: str = EXPECTED_CHANNEL):
    acct = account(acct_id, "youtube", channel_id=channel_id, active_hours="22:00-22:05")
    acct.profile_dir = str(home / "profiles" / acct_id)
    Path(acct.profile_dir).mkdir(parents=True, exist_ok=True)
    return acct


def _seed_published_yt(
    env,
    *,
    video_id: str,
    idx: int,
    title: str,
    description: str,
    brief_text: str = "Clip the best moments.",
    exact: bool = False,
    required_tags: list[str] | None = None,
) -> tuple[int, str, str]:
    camp = make_campaign(
        id=f"camp-{idx}",
        platforms=["youtube"],
        required_tags=list(required_tags or []),
        required_mentions=[],
        brief_text=brief_text,
    )
    db.save_campaign(env.conn, camp)
    clip = ClipRecord(
        id=f"clip-{idx}",
        campaign_id=camp.id,
        source_sha256="sha",
        path=str(env.home / f"clip-{idx}.mp4"),
        duration_s=20.0,
        caption_text=description,
        hashtags=[],
        title=title,
    )
    env.conn.execute(
        "INSERT INTO clips(id,campaign_id,status,json) VALUES(?,?,?,?)",
        (clip.id, camp.id, "posted", json.dumps(clip.to_dict())),
    )
    key = f"{clip.id}:yt1"
    cur = env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_id,post_url,posted_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            clip.id,
            "yt1",
            "youtube",
            key,
            "published",
            video_id,
            f"https://www.youtube.com/shorts/{video_id}",
            "2026-12-26T10:00:00+00:00",
        ),
    )
    pid = int(cur.lastrowid)
    db.kv_set(env.conn, f"{HANDED_PREFIX}{key}", json.dumps([description, title]))
    if exact:
        env.conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?)",
            (f"{exactcaption.KEY_PREFIX}{clip.id}", json.dumps([description, title])),
        )
    env.conn.commit()
    return pid, key, clip.id


@pytest.fixture
def studio(make_env, monkeypatch):
    srv = LocalStudioServer(channel_id=EXPECTED_CHANNEL)
    env = make_env([account("yt1", "youtube", channel_id=EXPECTED_CHANNEL, active_hours="22:00-22:05")])
    env.cfg.accounts[0].profile_dir = str(env.home / "profiles" / "yt1")
    Path(env.cfg.accounts[0].profile_dir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(adlabel, "_clock", lambda: QUIET_NOW)
    with patch_studio(monkeypatch, srv):
        yield env, srv
    env.conn.close()
    srv.close()


def _assert_untouched_media(srv: LocalStudioServer, video_id: str, orig: dict) -> None:
    now = srv.snapshot(video_id)
    assert now["deleted"] is False
    assert now["title"] == orig["title"]
    assert now["video_blob_sha256"] == orig["video_blob_sha256"]


def test_upload_checkbox_on_for_paid_and_off_for_unpaid_and_warmup(studio):
    env, srv = studio
    v_paid = env.home / "clip-paid.mp4"
    v_unpaid = env.home / "clip-unpaid.mp4"
    v_warm = env.home / "clip-warm.mp4"
    v_paid.write_bytes(b"\x00\x00\x00\x18ftypmp42-paid")
    v_unpaid.write_bytes(b"\x00\x00\x00\x18ftypmp42-unpaid")
    v_warm.write_bytes(b"\x00\x00\x00\x18ftypmp42-warm")

    # Paid upload (LI1 requires a live campaign with ends_at > now and a fresh accepting reading)
    paid_camp = make_campaign(
        id="paid-up",
        platforms=["youtube"],
        required_tags=["#RaceDay"],
        required_mentions=[],
        ends_at="2099-01-01T00:00:00+00:00",
    )
    db.save_campaign(env.conn, paid_camp)
    campaignstatus.record(
        env.conn,
        paid_camp.id,
        campaignstatus.Reading(accepting=True, reason="Accepting submissions", ts=datetime.now(timezone.utc)),
    )
    env.conn.execute("INSERT INTO clips(id,campaign_id,status,json) VALUES('c-paid','paid-up','posting','{}')")
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES('c-paid','yt1','youtube','c-paid:yt1','pending')"
    )
    env.conn.commit()
    res_paid = post(env.cfg, "youtube", "yt1", str(v_paid), "Fast lap around turn three", ["#RaceDay"], None, "c-paid:yt1")
    assert res_paid.status == "published", res_paid.error
    paid_vid = srv.snapshot(res_paid.post_id)
    assert paid_vid["paid_promotion"] is True
    assert paid_vid["description"].startswith("#ad ")
    assert "#ad" not in paid_vid["title"].casefold()
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}c-paid:yt1") == "confirmed"

    # Unpaid upload
    db.save_campaign(env.conn, unpaid.campaign("youtube"))
    env.conn.execute("INSERT INTO clips(id,campaign_id,status,json) VALUES('c-unpaid',?,'posting','{}')", (unpaid.CAMPAIGN_ID,))
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES('c-unpaid','yt1','youtube','c-unpaid:yt1','pending')"
    )
    env.conn.commit()
    res_unpaid = post(env.cfg, "youtube", "yt1", str(v_unpaid), "Just a weekend ride", ["#cycling"], None, "c-unpaid:yt1")
    assert res_unpaid.status == "published", res_unpaid.error
    unpaid_vid = srv.snapshot(res_unpaid.post_id)
    assert unpaid_vid["paid_promotion"] is False
    assert "#ad" not in unpaid_vid["description"].casefold()
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}c-unpaid:yt1") is None

    # Warm-up upload
    db.save_campaign(env.conn, make_campaign(id="warm-c", source="warmup", platforms=["youtube"], required_tags=[], required_mentions=[]))
    env.conn.execute("INSERT INTO clips(id,campaign_id,status,json) VALUES('c-warm','warm-c','posting','{}')")
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES('c-warm','yt1','youtube','c-warm:yt1','pending')"
    )
    env.conn.commit()
    res_warm = post(env.cfg, "youtube", "yt1", str(v_warm), "Warmup sunset clip", ["#sunset"], None, "c-warm:yt1")
    assert res_warm.status == "published", res_warm.error
    warm_vid = srv.snapshot(res_warm.post_id)
    assert warm_vid["paid_promotion"] is False
    assert "#ad" not in warm_vid["description"].casefold()


@pytest.mark.parametrize(
    ("mode", "expect_on", "expect_kv"),
    [
        ("already_on", True, "confirmed"),
        ("missing", False, "pending"),
        ("doubled", False, "pending"),
        ("flips_back", False, "pending"),
    ],
)
def test_upload_checkbox_quirks_on_server(studio, mode, expect_on, expect_kv):
    env, srv = studio
    srv.upload_checkbox_mode = mode
    video_file = env.home / f"clip-{mode}.mp4"
    video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    camp = make_campaign(
        id=f"camp-{mode}",
        platforms=["youtube"],
        required_tags=[],
        required_mentions=[],
        ends_at="2099-01-01T00:00:00+00:00",
    )
    db.save_campaign(env.conn, camp)
    campaignstatus.record(
        env.conn,
        camp.id,
        campaignstatus.Reading(accepting=True, reason="Accepting submissions", ts=datetime.now(timezone.utc)),
    )
    cid = f"c-{mode}"
    key = f"{cid}:yt1"
    env.conn.execute("INSERT INTO clips(id,campaign_id,status,json) VALUES(?,?,'posting','{}')", (cid, camp.id))
    env.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,'youtube',?,'pending')",
        (cid, "yt1", key),
    )
    env.conn.commit()

    res = post(env.cfg, "youtube", "yt1", str(video_file), "Clean climb up the pass", ["#climbing"], None, key)
    assert res.status == "published", res.error
    vid = srv.snapshot(res.post_id)
    assert vid["paid_promotion"] is expect_on
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") == expect_kv


def test_backfill_normal_ban_exact_and_already_tagged(studio):
    env, srv = studio
    specs = [
        ("VID00000001", "Normal video", "Original description\n\n#camping", "Clip best moments.", False, "#ad Original description\n\n#camping"),
        ("VID00000002", "Banned extra tags", "Original banned\n\n#BrandTag", "No extra hashtags.", False, "Original banned\n\n#BrandTag"),
        ("VID00000003", "Exact caption video", "Exact text stays verbatim", "Clip best moments.", True, "Exact text stays verbatim"),
        ("VID00000004", "Already has tag", "#sponsored Already tagged line", "Clip best moments.", False, "#sponsored Already tagged line"),
    ]
    originals = {}
    keys = {}
    for idx, (vid, title, desc, brief, is_exact, _want_desc) in enumerate(specs, start=1):
        originals[vid] = dict(srv.add_video(vid, title=title, description=desc, paid_promotion=False))
        _, key, _ = _seed_published_yt(env, video_id=vid, idx=idx, title=title, description=desc, brief_text=brief, exact=is_exact)
        keys[vid] = key

    report = adlabel.backfill(env.conn, env.cfg)
    assert [r["action"] for r in report] == ["verified"] * 4

    for vid, _title, _desc, _brief, _is_exact, want_desc in specs:
        after = srv.snapshot(vid)
        assert after["paid_promotion"] is True
        assert after["description"] == want_desc
        assert after["save_count"] == 1
        _assert_untouched_media(srv, vid, originals[vid])
        assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{keys[vid]}") == "confirmed"


def test_backfill_slow_save_and_editor_trailing_spaces(studio):
    env, srv = studio
    orig_slow = dict(srv.add_video("VIDSLOW0001", title="Slow save title", description="Needs time to save", save_delay_ms=1100))
    orig_sp = dict(srv.add_video("VIDSPAC0002", title="Space title", description="Line one\nLine two", editor_trailing_spaces=True))
    _, k_slow, _ = _seed_published_yt(env, video_id="VIDSLOW0001", idx=1, title="Slow save title", description="Needs time to save")
    _, k_sp, _ = _seed_published_yt(env, video_id="VIDSPAC0002", idx=2, title="Space title", description="Line one\nLine two")

    report = adlabel.backfill(env.conn, env.cfg)
    assert [r["action"] for r in report] == ["verified", "verified"], report

    slow_after = srv.snapshot("VIDSLOW0001")
    assert slow_after["paid_promotion"] is True
    assert slow_after["description"] == "#ad Needs time to save"
    assert slow_after["save_count"] == 1
    _assert_untouched_media(srv, "VIDSLOW0001", orig_slow)
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{k_slow}") == "confirmed"

    sp_after = srv.snapshot("VIDSPAC0002")
    assert sp_after["paid_promotion"] is True
    assert "\n".join(ln.rstrip() for ln in sp_after["description"].split("\n")) == "#ad Line one\nLine two"
    assert sp_after["save_count"] == 1
    assert sp_after["deleted"] is False
    assert sp_after["title"].rstrip() == orig_sp["title"]
    assert sp_after["video_blob_sha256"] == orig_sp["video_blob_sha256"]
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{k_sp}") == "confirmed"


@pytest.mark.parametrize(
    ("vid", "kwargs", "expect_action", "expect_paid", "expect_saves", "expect_confirmed"),
    [
        ("VIDLOST0001", dict(description="Plain desc", drop_save=True), "failed", False, 0, False),
        ("VIDMISS0002", dict(description="Plain desc", checkbox_mode="missing"), "failed", False, 0, False),
        ("VIDDOUB0003", dict(description="Plain desc", checkbox_mode="doubled"), "failed", False, 0, False),
        ("VIDFLIP0004", dict(description="Plain desc", checkbox_mode="flips_back"), "failed", False, 0, False),
        ("VIDSFLP0005", dict(description="Plain desc", checkbox_mode="server_flips_back"), "failed", False, 1, False),
        ("VIDONOK0006", dict(description="#ad Already labelled", paid_promotion=True), "verified", True, 0, True),
        ("VIDONTG0007", dict(description="Needs tag only", paid_promotion=True), "verified", True, 1, True),
    ],
)
def test_backfill_save_and_checkbox_edge_cases(studio, vid, kwargs, expect_action, expect_paid, expect_saves, expect_confirmed):
    env, srv = studio
    desc = kwargs["description"]
    orig = dict(srv.add_video(vid, title="Stable title", **kwargs))
    _, key, _ = _seed_published_yt(env, video_id=vid, idx=1, title="Stable title", description=desc)

    report = adlabel.backfill(env.conn, env.cfg)
    assert len(report) == 1 and report[0]["action"] == expect_action, report

    after = srv.snapshot(vid)
    assert after["paid_promotion"] is expect_paid
    assert after["save_count"] == expect_saves
    _assert_untouched_media(srv, vid, orig)
    if expect_confirmed:
        assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") == "confirmed"
    else:
        assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") != "confirmed"


def test_backfill_stops_on_login_page_and_refuses_other_channel(studio):
    env, srv = studio
    orig = dict(srv.add_video("VIDAUTH0001", title="Auth title", description="Auth desc"))
    _, key, _ = _seed_published_yt(env, video_id="VIDAUTH0001", idx=1, title="Auth title", description="Auth desc")

    # Login page -> immediate stop, server untouched.
    srv.login_mode = "google"
    rep_login = adlabel.backfill(env.conn, env.cfg)
    assert rep_login[0]["action"] == "stop", rep_login
    assert srv.snapshot("VIDAUTH0001")["save_count"] == 0
    assert srv.snapshot("VIDAUTH0001")["paid_promotion"] is False
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None

    # Another channel -> refuses edit, server untouched.
    srv.login_mode = None
    srv.active_channel_id = OTHER_CHANNEL
    rep_chan = adlabel.backfill(env.conn, env.cfg)
    assert rep_chan[0]["action"] == "failed", rep_chan
    assert "channel" in rep_chan[0]["reason"].casefold()
    assert srv.snapshot("VIDAUTH0001")["save_count"] == 0
    assert srv.snapshot("VIDAUTH0001")["paid_promotion"] is False
    _assert_untouched_media(srv, "VIDAUTH0001", orig)
    assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None


def test_backfill_skips_when_studio_text_changed_by_hand(studio):
    env, srv = studio
    # Server has hand-edited description (Video 1) and hand-edited title (Video 2).
    v1 = dict(srv.add_video("VIDHAND0001", title="Same title", description="Owner edited this by hand"))
    v2 = dict(srv.add_video("VIDHAND0002", title="Owner changed title", description="Same desc"))
    _, k1, _ = _seed_published_yt(env, video_id="VIDHAND0001", idx=1, title="Same title", description="Stored bot desc")
    _, k2, _ = _seed_published_yt(env, video_id="VIDHAND0002", idx=2, title="Stored bot title", description="Same desc")

    report = adlabel.backfill(env.conn, env.cfg)
    assert [r["action"] for r in report] == ["skip", "skip"], report

    for vid, orig, key in (("VIDHAND0001", v1, k1), ("VIDHAND0002", v2, k2)):
        after = srv.snapshot(vid)
        assert after["save_count"] == 0
        assert after["paid_promotion"] is False
        assert after["description"] == orig["description"]
        _assert_untouched_media(srv, vid, orig)
        assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{key}") is None


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""


def test_editor_blank_lines_br_agreement_and_dl4_refusal(studio):
    """Stand-in Save and product reader agree on blank lines and <br>, and DL4 refuses real mismatch."""
    env, srv = studio
    from autoclip.post import browser as B
    from autoclip.post import youtube

    srv.add_video("VIDREAD0001", title="Read check", description="Initial", paid_promotion=False)
    typed_cases = [
        "Line one\n\n#camping",
        "Line one\n\n\n#camping",
        "\nLine two\n#camping",
    ]
    br_cases = [
        ("Line one<br>Line two", "Line one\nLine two"),
        ("Line one<br><br>#camping", "Line one\n\n#camping"),
        ("<br>Line two<br>#camping", "\nLine two\n#camping"),
    ]
    with B.open_profile(env.cfg.accounts[0].profile_dir, cfg=env.cfg) as (_ctx, page):
        page.goto("https://studio.youtube.com/video/VIDREAD0001/edit")
        box = page.locator(youtube.DESC_BOX)
        saves = 0
        for sample in typed_cases:
            box.fill(sample)
            assert youtube._edit_text(page, youtube.DESC_BOX) == sample
            page.locator("#save-button").click()
            saves += 1
            page.wait_for_function("() => document.getElementById('save-button').disabled === true")
            assert srv.snapshot("VIDREAD0001")["save_count"] == saves
            assert srv.snapshot("VIDREAD0001")["description"] == sample
        for html_str, expected in br_cases:
            page.evaluate(
                """([sel, h]) => {
                    const el = document.querySelector(sel);
                    el.innerHTML = h;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                }""",
                [youtube.DESC_BOX, html_str],
            )
            assert youtube._edit_text(page, youtube.DESC_BOX) == expected
            page.locator("#save-button").click()
            saves += 1
            page.wait_for_function("() => document.getElementById('save-button').disabled === true")
            assert srv.snapshot("VIDREAD0001")["save_count"] == saves
            assert srv.snapshot("VIDREAD0001")["description"] == expected

    # DL4: stored description genuinely has two blank lines when one blank line was recorded -> refuse, do not edit.
    srv.add_video(
        "VIDDL400001",
        title="Blank mismatch",
        description="Original description\n\n\n#camping",
        paid_promotion=False,
    )
    _seed_published_yt(
        env,
        video_id="VIDDL400001",
        idx=50,
        title="Blank mismatch",
        description="Original description\n\n#camping",
    )
    report = adlabel.backfill(env.conn, env.cfg)
    assert len(report) == 1
    assert report[0]["action"] == "skip", report
    assert "differs" in report[0]["reason"].casefold(), report
    snap = srv.snapshot("VIDDL400001")
    assert snap["save_count"] == 0
    assert snap["description"] == "Original description\n\n\n#camping"
    assert snap["paid_promotion"] is False
