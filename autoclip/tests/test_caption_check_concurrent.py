"""Concurrent state-change tests for autoclip.captioncheck (rules CQ1 to CQ9).

Written strictly from autoclip/docs/INVARIANTS.md (rules CQ1 to CQ9 and J4b)
and the public contract of autoclip.captioncheck. Uses real temporary SQLite
databases under tmp_path and mutates state through a second independent SQLite
connection while the fake text writer is running.
"""
from __future__ import annotations

import io
import json
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from autoclip import cli, config, db
from autoclip.types import Campaign, ClipRecord, Source
from conftest import iso as fmt_iso
from conftest import make_campaign

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=30)
FAR_FUTURE = "2030-06-30T00:00:00+00:00"

SPOKEN_WORDS = (
    "A skunk wandered into the backyard and carried away the entire picnic basket "
    "before anyone moved."
)
NEW_TITLE = "Skunk stole the whole picnic basket"
NEW_CAPTION_LINE = "A skunk wandered into the backyard and carried away the entire picnic basket."


def _cc():
    """Import the public autoclip.captioncheck module on demand."""
    from autoclip import captioncheck

    return captioncheck


def _lead_line(caption_text: str) -> str:
    for line in str(caption_text or "").splitlines():
        s = line.strip()
        if s:
            return s
    return ""


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, now: datetime = NOW) -> None:
    def _fake_iso(dt: datetime | None = None) -> str:
        return fmt_iso(dt or now)

    monkeypatch.setattr(config, "iso", _fake_iso)
    monkeypatch.setattr(db, "iso", _fake_iso)


def _make_world(
    base_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime = NOW,
) -> tuple[Path, config.Config, sqlite3.Connection]:
    _freeze_clock(monkeypatch, now)
    home = base_dir / "autoclip_home"
    pk_home = base_dir / "publikclip_home"
    home.mkdir(parents=True, exist_ok=True)
    pk_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk_home))
    acct_list = [
        {
            "id": "ig1",
            "platform": "instagram",
            "niche": "podcasts",
            "created_at": fmt_iso(CREATED),
            "active_hours": "00:00-23:59",
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "niche": "podcasts",
            "created_at": fmt_iso(CREATED),
            "active_hours": "00:00-23:59",
        },
    ]
    for a in acct_list:
        (home / "profiles" / a["id"]).mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(json.dumps({"accounts": acct_list}), encoding="utf-8")
    (home / "settings.yaml").write_text(
        json.dumps(
            {
                "clips_per_source": 3,
                "loop_sleep_s": 0,
                "clip_buffer": 10,
                "min_free_gb": 0,
                "min_gap_minutes": 0,
                "timezone": "UTC",
            }
        ),
        encoding="utf-8",
    )
    cfg = config.load()
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    return home, cfg, conn


def _open_other_conn(cfg: config.Config) -> sqlite3.Connection:
    other = sqlite3.connect(str(cfg.db_path), timeout=2.0)
    other.row_factory = sqlite3.Row
    return other


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), out.getvalue(), err.getvalue()


def _make_live_campaign(camp_id: str = "cr-race-1") -> Campaign:
    return make_campaign(
        id=camp_id,
        title="I Cooked For a Monkey (YT only)",
        platforms=["youtube"],
        cpm_by_platform={"youtube": 3.0},
        required_tags=["#wildlife", "#ad"],
        required_mentions=["@wildshow"],
        ends_at=FAR_FUTURE,
    )


def _seed_clip(
    conn: sqlite3.Connection,
    cfg: config.Config,
    campaign: Campaign,
    *,
    clip_id: str,
    title: str = "I Cooked For a Monkey (YT only)",
    caption_text: str = (
        "Chef Marcus cooked for a monkey (YT only)\n\n"
        "Credit: Wild Show\n\n"
        "@wildshow\n"
        "#wildlife #ad"
    ),
    hashtags: list[str] | None = None,
    status: str = "ready",
    campaign_status: str = "joined",
) -> ClipRecord:
    db.save_campaign(conn, campaign, status=campaign_status)
    src_dir = cfg.sources_dir / campaign.id
    src_dir.mkdir(parents=True, exist_ok=True)
    src_file = src_dir / f"{clip_id}_src.mp4"
    src_file.write_bytes(b"fake-source-bytes")
    src_sha = f"sha-{clip_id}"
    db.save_source(conn, Source(campaign_id=campaign.id, path=str(src_file), sha256=src_sha))

    clip_dir = cfg.clips_dir / campaign.id
    clip_dir.mkdir(parents=True, exist_ok=True)
    clip_path = clip_dir / f"{clip_id}.mp4"
    clip_path.write_bytes(b"fake-clip-bytes")

    rec = ClipRecord(
        id=clip_id,
        campaign_id=campaign.id,
        source_sha256=src_sha,
        path=str(clip_path),
        duration_s=32.0,
        score=85.0,
        best_platform=campaign.platforms[0] if campaign.platforms else "youtube",
        originality=["context_card"],
        caption_preset="bold",
        card_style="a",
        phash=f"ph-{clip_id}",
        caption_text=caption_text,
        hashtags=list(hashtags or ["#wildlife", "#ad"]),
        title=title,
        segments=[{"start": 0.0, "end": 32.0}],
    )
    db.save_clip(conn, rec, status=status)
    return rec


def _seed_hold_new_clip(
    conn: sqlite3.Connection,
    cfg: config.Config,
    campaign: Campaign,
    *,
    clip_id: str,
    hold_reason: str = "check captions before posting",
) -> tuple[ClipRecord, str]:
    db.kv_set(conn, db.HOLD_NEW_KEY, hold_reason)
    rec = _seed_clip(conn, cfg, campaign, clip_id=clip_id, status="ready")
    db.kv_set(conn, db.HOLD_NEW_KEY, "")
    assert _clip_status(conn, rec.id) == "excluded"
    hold_raw = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}")
    assert hold_raw is not None
    assert json.loads(hold_raw).get("by") == "hold-new"
    return rec, hold_raw


def _clip_status(conn: sqlite3.Connection, clip_id: str) -> str:
    row = conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()
    assert row is not None, f"missing clip row {clip_id}"
    return str(row["status"])


def _posts_rows(conn: sqlite3.Connection, clip_id: str) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
        "verified_public, short_confirmed, posted_at FROM posts WHERE clip_id=? ORDER BY id",
        (clip_id,),
    ).fetchall()
    return [tuple(r) for r in rows]


def _make_racing_writer(
    mutate_fn: Callable[[], None],
) -> tuple[Callable[[str, list[str]], tuple[str, str]], list[int]]:
    calls: list[int] = []

    def _writer(_words: str, _names: list[str]) -> tuple[str, str]:
        calls.append(1)
        if len(calls) == 1:
            mutate_fn()
        return (NEW_TITLE, NEW_CAPTION_LINE)

    return _writer, calls


def _run_hold_new_entry(
    cc: Any,
    entry: str,
    conn: sqlite3.Connection,
    cfg: config.Config,
    writer: Callable[[str, list[str]], tuple[str, str]],
) -> Any:
    if entry == "repair":
        return cc.repair(conn, cfg, apply=True, writer=writer)
    if entry == "check_stored":
        return cc.check_stored(conn, cfg, writer=writer, limit=2)
    raise AssertionError(f"unknown entry {entry!r}")


# ===========================================================================
# 4. Positive controls: nothing changes during writing
# ===========================================================================


@pytest.mark.parametrize("entry", ["repair", "check_stored"])
def test_positive_control_hold_new_clip_is_repaired_and_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-pos-hn-{entry}")
        rec, _hold_raw = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-pos-hn-{entry}")
        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(lambda: None)

        out = _run_hold_new_entry(cc, entry, conn, cfg, writer)

        assert len(calls) >= 1
        if entry == "repair":
            assert [r["clip_id"] for r in out] == [rec.id]
        else:
            assert out == 1
        assert _clip_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert updated.title == NEW_TITLE
        assert _lead_line(updated.caption_text) == NEW_CAPTION_LINE
        for kept in ("Credit: Wild Show", "@wildshow", "#wildlife", "#ad"):
            assert kept in updated.caption_text


@pytest.mark.parametrize("entry", ["check_stored", "check_clip"])
def test_positive_control_ready_clip_is_checked_and_updated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-pos-ready-{entry}")
        rec = _seed_clip(conn, cfg, camp, clip_id=f"clip-pos-ready-{entry}", status="ready")
        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(lambda: None)

        if entry == "check_stored":
            n = cc.check_stored(conn, cfg, writer=writer, limit=2)
            assert n == 1
        else:
            res = cc.check_clip(conn, cfg, rec.id, writer=writer)
            assert res is not None

        assert len(calls) >= 1
        assert _clip_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert updated.title == NEW_TITLE
        assert _lead_line(updated.caption_text) == NEW_CAPTION_LINE
        for kept in ("Credit: Wild Show", "@wildshow", "#wildlife", "#ad"):
            assert kept in updated.caption_text


# ===========================================================================
# 1. Hold-new clip: person holds it with their own hold during writing
# ===========================================================================


@pytest.mark.parametrize("entry", ["repair", "check_stored"])
def test_hold_new_clip_keeps_person_hold_set_during_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r1-person-{entry}")
        rec, _orig_hold = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-r1-person-{entry}")
        orig_title = rec.title
        orig_caption = rec.caption_text
        orig_hashtags = list(rec.hashtags)
        person_hold_raw = json.dumps(
            {
                "reason": "owner hold: wait until sponsor approves wording",
                "ts": fmt_iso(NOW + timedelta(seconds=15)),
                "by": "owner",
            }
        )

        def _person_holds() -> None:
            with closing(_open_other_conn(cfg)) as other:
                db.kv_set(other, f"{db.CLIP_HOLD_PREFIX}{rec.id}", person_hold_raw)

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_person_holds)

        out = _run_hold_new_entry(cc, entry, conn, cfg, writer)

        assert len(calls) >= 1
        if entry == "repair":
            assert rec.id not in {r["clip_id"] for r in out}
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == person_hold_raw
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption
        assert stored.hashtags == orig_hashtags


@pytest.mark.parametrize("entry", ["repair", "check_stored"])
def test_hold_new_clip_keeps_cli_release_and_person_hold_during_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r1-cli-{entry}")
        rec, _orig_hold = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-r1-cli-{entry}")
        orig_title = rec.title
        orig_caption = rec.caption_text
        captured_hold: list[str] = []

        def _person_cli_hold() -> None:
            rc_rel, _o1, e1 = _run_cli(["clip-release", rec.id])
            assert rc_rel == 0, e1
            rc_h, _o2, e2 = _run_cli(["clip-hold", rec.id, "--reason", "manual owner check"])
            assert rc_h == 0, e2
            with closing(_open_other_conn(cfg)) as other:
                val = db.kv_get(other, f"{db.CLIP_HOLD_PREFIX}{rec.id}")
                assert val is not None
                captured_hold.append(val)

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_person_cli_hold)

        out = _run_hold_new_entry(cc, entry, conn, cfg, writer)

        assert len(calls) >= 1
        assert len(captured_hold) == 1
        if entry == "repair":
            assert rec.id not in {r["clip_id"] for r in out}
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == captured_hold[0]
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption


# ===========================================================================
# 2. Hold-new clip: review / campaign done / never-join / exclude reason
# ===========================================================================


@pytest.mark.parametrize("entry", ["repair", "check_stored"])
@pytest.mark.parametrize(
    "step_kind",
    ["review_waiting", "campaign_done", "never_join", "exclude_reason"],
)
def test_hold_new_clip_stays_held_and_unchanged_on_concurrent_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, step_kind: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r2-{entry}-{step_kind}")
        rec, orig_hold = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-r2-{entry}-{step_kind}")
        orig_title = rec.title
        orig_caption = rec.caption_text
        orig_hashtags = list(rec.hashtags)

        def _apply_step() -> None:
            with closing(_open_other_conn(cfg)) as other:
                if step_kind == "review_waiting":
                    other.execute(
                        "INSERT INTO clip_reviews(clip_id, account_id, expires_at, state, note) "
                        "VALUES(?,?,?,?,?)",
                        (
                            rec.id,
                            "yt1",
                            fmt_iso(NOW + timedelta(hours=24)),
                            "waiting",
                            "owner opened review mid-check",
                        ),
                    )
                    other.commit()
                elif step_kind == "campaign_done":
                    other.execute("UPDATE campaigns SET status='done' WHERE id=?", (camp.id,))
                    other.commit()
                elif step_kind == "never_join":
                    db.kv_set(other, f"never_join:{camp.id}", "owner marked never-join mid-check")
                elif step_kind == "exclude_reason":
                    db.kv_set(other, f"exclude_reason:{rec.id}", "quality check failed mid-check")

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_apply_step)

        out = _run_hold_new_entry(cc, entry, conn, cfg, writer)

        assert len(calls) >= 1
        if entry == "repair":
            assert rec.id not in {r["clip_id"] for r in out}
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == orig_hold
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption
        assert stored.hashtags == orig_hashtags

        if step_kind == "review_waiting":
            row = conn.execute(
                "SELECT state, note FROM clip_reviews WHERE clip_id=?", (rec.id,)
            ).fetchone()
            assert row is not None
            assert row["state"] == "waiting"
            assert row["note"] == "owner opened review mid-check"
        elif step_kind == "campaign_done":
            row = conn.execute("SELECT status FROM campaigns WHERE id=?", (camp.id,)).fetchone()
            assert row is not None and row["status"] == "done"
        elif step_kind == "never_join":
            assert db.kv_get(conn, f"never_join:{camp.id}") == "owner marked never-join mid-check"
        elif step_kind == "exclude_reason":
            assert db.kv_get(conn, f"exclude_reason:{rec.id}") == "quality check failed mid-check"


# ===========================================================================
# 3. Ready clip: held by a person, or posted, during writing
# ===========================================================================


@pytest.mark.parametrize("entry", ["check_stored", "check_clip"])
def test_ready_clip_held_by_person_during_writer_stays_excluded_with_hold_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r3-hold-{entry}")
        rec = _seed_clip(conn, cfg, camp, clip_id=f"clip-r3-hold-{entry}", status="ready")
        captured_hold: list[str] = []

        def _person_holds_ready_clip() -> None:
            rc, _out, err = _run_cli(["clip-hold", rec.id, "--reason", "owner held during check"])
            assert rc == 0, err
            with closing(_open_other_conn(cfg)) as other:
                val = db.kv_get(other, f"{db.CLIP_HOLD_PREFIX}{rec.id}")
                assert val is not None
                captured_hold.append(val)

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_person_holds_ready_clip)

        if entry == "check_stored":
            cc.check_stored(conn, cfg, writer=writer, limit=2)
        else:
            cc.check_clip(conn, cfg, rec.id, writer=writer)

        assert len(calls) >= 1
        assert len(captured_hold) == 1
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == captured_hold[0]


@pytest.mark.parametrize("entry", ["check_stored", "check_clip"])
def test_ready_clip_posted_during_writer_stays_posted_and_texts_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r3-post-{entry}")
        rec = _seed_clip(conn, cfg, camp, clip_id=f"clip-r3-post-{entry}", status="ready")
        orig_title = rec.title
        orig_caption = rec.caption_text
        orig_hashtags = list(rec.hashtags)
        expected_posts: list[tuple[Any, ...]] = []

        def _post_clip() -> None:
            with closing(_open_other_conn(cfg)) as other:
                other.execute("UPDATE clips SET status='posted' WHERE id=?", (rec.id,))
                other.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, "
                    "post_url, post_id, verified_public, short_confirmed, posted_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec.id,
                        "yt1",
                        "youtube",
                        f"race-post-{rec.id}",
                        "published",
                        f"https://www.youtube.com/shorts/{rec.id}",
                        f"yt_{rec.id}",
                        1,
                        1,
                        fmt_iso(NOW + timedelta(seconds=10)),
                    ),
                )
                other.commit()
                expected_posts.extend(_posts_rows(other, rec.id))

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_post_clip)

        if entry == "check_stored":
            cc.check_stored(conn, cfg, writer=writer, limit=2)
        else:
            cc.check_clip(conn, cfg, rec.id, writer=writer)

        assert len(calls) >= 1
        assert len(expected_posts) == 1
        assert _clip_status(conn, rec.id) == "posted"
        assert _posts_rows(conn, rec.id) == expected_posts
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption
        assert stored.hashtags == orig_hashtags


@pytest.mark.parametrize("entry", ["check_stored", "check_clip"])
def test_ready_clip_posting_in_flight_during_writer_stays_posting_and_texts_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r3-inflight-{entry}")
        rec = _seed_clip(conn, cfg, camp, clip_id=f"clip-r3-inflight-{entry}", status="ready")
        orig_title = rec.title
        orig_caption = rec.caption_text
        expected_posts: list[tuple[Any, ...]] = []

        def _start_posting() -> None:
            with closing(_open_other_conn(cfg)) as other:
                other.execute("UPDATE clips SET status='posting' WHERE id=?", (rec.id,))
                other.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, "
                    "post_url, post_id, verified_public, short_confirmed, posted_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec.id,
                        "yt1",
                        "youtube",
                        f"race-pending-{rec.id}",
                        "pending",
                        None,
                        None,
                        0,
                        0,
                        None,
                    ),
                )
                other.commit()
                expected_posts.extend(_posts_rows(other, rec.id))

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_start_posting)

        if entry == "check_stored":
            cc.check_stored(conn, cfg, writer=writer, limit=2)
        else:
            cc.check_clip(conn, cfg, rec.id, writer=writer)

        assert len(calls) >= 1
        assert len(expected_posts) == 1
        assert _clip_status(conn, rec.id) == "posting"
        assert _posts_rows(conn, rec.id) == expected_posts
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption


@pytest.mark.parametrize("entry", ["check_stored", "check_clip"])
@pytest.mark.parametrize("post_status", ["published", "pending"])
def test_ready_clip_with_post_row_inserted_during_writer_does_not_rewrite_texts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, post_status: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r3-postrow-{entry}-{post_status}")
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id=f"clip-r3-postrow-{entry}-{post_status}",
            status="ready",
        )
        orig_title = rec.title
        orig_caption = rec.caption_text
        expected_posts: list[tuple[Any, ...]] = []

        def _insert_post_row() -> None:
            with closing(_open_other_conn(cfg)) as other:
                other.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, "
                    "post_url, post_id, verified_public, short_confirmed, posted_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec.id,
                        "yt1",
                        "youtube",
                        f"race-row-{post_status}-{rec.id}",
                        post_status,
                        f"https://www.youtube.com/shorts/{rec.id}" if post_status == "published" else None,
                        f"yt_{rec.id}" if post_status == "published" else None,
                        1 if post_status == "published" else 0,
                        1 if post_status == "published" else 0,
                        fmt_iso(NOW + timedelta(seconds=10)) if post_status == "published" else None,
                    ),
                )
                other.commit()
                expected_posts.extend(_posts_rows(other, rec.id))

        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(_insert_post_row)

        if entry == "check_stored":
            cc.check_stored(conn, cfg, writer=writer, limit=2)
        else:
            cc.check_clip(conn, cfg, rec.id, writer=writer)

        assert len(calls) >= 1
        assert len(expected_posts) == 1
        assert _posts_rows(conn, rec.id) == expected_posts
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption


# ===========================================================================
# 5. Hold lifted once and set again by hold-new for the same text is not lifted
# ===========================================================================


@pytest.mark.parametrize("first_entry", ["repair", "check_stored"])
def test_reapplied_hold_new_for_same_text_is_not_lifted_a_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r5-{first_entry}")
        rec, _orig_hold = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-r5-{first_entry}")
        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(lambda: None)

        first_out = _run_hold_new_entry(cc, first_entry, conn, cfg, writer)
        if first_entry == "repair":
            assert [r["clip_id"] for r in first_out] == [rec.id]
        else:
            assert first_out == 1
        assert _clip_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        after_first = db.get_clip(conn, rec.id)
        assert after_first is not None
        calls_after_first = len(calls)

        rehold_raw = json.dumps(
            {
                "reason": "re-held by hold-new for same text",
                "ts": fmt_iso(NOW + timedelta(minutes=5)),
                "by": "hold-new",
            }
        )
        conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (rec.id,))
        db.kv_set(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}", rehold_raw)
        conn.commit()

        second_repair = cc.repair(conn, cfg, apply=True, writer=writer)
        assert second_repair == []
        assert len(calls) == calls_after_first
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == rehold_raw
        after_second = db.get_clip(conn, rec.id)
        assert after_second is not None
        assert after_second.title == after_first.title
        assert after_second.caption_text == after_first.caption_text

        second_stored = cc.check_stored(conn, cfg, writer=writer, limit=10)
        assert second_stored == 0
        assert len(calls) == calls_after_first
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == rehold_raw


@pytest.mark.parametrize("entry", ["repair", "check_stored"])
@pytest.mark.parametrize("words_result", [SPOKEN_WORDS, None], ids=["spoken", "unread_cq9"])
def test_hold_new_clip_keeps_person_hold_set_during_speech_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    words_result: str | None,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        tag = "spoken" if words_result is not None else "unread"
        camp = _make_live_campaign(f"cr-speech-{entry}-{tag}")
        rec, _orig_hold = _seed_hold_new_clip(conn, cfg, camp, clip_id=f"clip-speech-{entry}-{tag}")
        orig_title = rec.title
        orig_caption = rec.caption_text
        person_hold_raw = json.dumps(
            {
                "reason": "owner hold during speech transcription",
                "ts": fmt_iso(NOW + timedelta(seconds=20)),
                "by": "owner",
            }
        )
        speech_calls: list[int] = []

        def _racing_words_of(_c: sqlite3.Connection, _cfg: config.Config, clip: ClipRecord) -> str | None:
            if clip.id != rec.id:
                return None
            speech_calls.append(1)
            if len(speech_calls) == 1:
                with closing(_open_other_conn(cfg)) as other:
                    db.kv_set(other, f"{db.CLIP_HOLD_PREFIX}{rec.id}", person_hold_raw)
            return words_result

        monkeypatch.setattr(cc, "words_of", _racing_words_of)
        writer, _writer_calls = _make_racing_writer(lambda: None)

        out = _run_hold_new_entry(cc, entry, conn, cfg, writer)

        assert len(speech_calls) >= 1
        if entry == "repair":
            assert rec.id not in {r["clip_id"] for r in out}
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == person_hold_raw
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert stored.title == orig_title
        assert stored.caption_text == orig_caption


@pytest.mark.parametrize("first_entry", ["repair", "check_stored"])
def test_reapplied_hold_new_for_already_valid_same_text_is_not_lifted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_entry: str
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = _make_live_campaign(f"cr-r5-same-{first_entry}")
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id=f"clip-r5-same-{first_entry}",
            title=NEW_TITLE,
            caption_text=f"{NEW_CAPTION_LINE}\n\n#wildlife #ad",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        assert _clip_status(conn, rec.id) == "excluded"
        monkeypatch.setattr(cc, "words_of", lambda _c, _cfg, c: SPOKEN_WORDS if c.id == rec.id else None)
        writer, calls = _make_racing_writer(lambda: None)

        _run_hold_new_entry(cc, first_entry, conn, cfg, writer)
        assert _clip_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        calls_after_first = len(calls)

        rehold_raw = json.dumps(
            {
                "reason": "re-held with same already-valid text",
                "ts": fmt_iso(NOW + timedelta(minutes=10)),
                "by": "hold-new",
            }
        )
        conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (rec.id,))
        db.kv_set(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}", rehold_raw)
        conn.commit()

        assert cc.repair(conn, cfg, apply=True, writer=writer) == []
        assert cc.check_stored(conn, cfg, writer=writer, limit=10) == 0
        assert len(calls) == calls_after_first
        assert _clip_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == rehold_raw
