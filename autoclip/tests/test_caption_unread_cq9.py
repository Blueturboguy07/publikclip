"""Independent tests for rule CQ9: unread speech is not silent.

Written strictly from autoclip/docs/INVARIANTS.md (rules CQ1 to CQ9 and the
public contract of autoclip.captioncheck). Exercises the real entry points
(check_clip and check_stored) on a real temporary AUTOCLIP_HOME SQLite database;
fakes only words_of and the writer spy.
"""
from __future__ import annotations

import itertools
import re
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import config, db
from autoclip.types import Campaign, ClipRecord, Source
from conftest import iso as fmt_iso
from conftest import make_campaign

SEED = 20261229
NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=30)
FAR_FUTURE = "2030-06-30T00:00:00+00:00"

EM_DASH = chr(0x2014)
EN_DASH = chr(0x2013)

PROP_SETTINGS = dict(
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.filter_too_much,
        HealthCheck.data_too_large,
    ],
)

_WORLD_SEQ = itertools.count(1)


def _cc():
    """Import the public autoclip.captioncheck module on demand."""
    from autoclip import captioncheck

    return captioncheck


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text or "")
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return no_marks.casefold()


def _make_world(
    base_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, config.Config, Any]:
    import json

    home = base_dir / f"cq9_home_{next(_WORLD_SEQ)}"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(home))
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


def _seed_clip(
    conn,
    cfg: config.Config,
    camp: Campaign,
    *,
    clip_id: str,
    title: str,
    caption_text: str,
    hashtags: list[str] | None = None,
    platform: str = "youtube",
    status: str = "ready",
    source_id: str | None = None,
    source_title: str = "Episode 42",
) -> ClipRecord:
    db.save_campaign(conn, camp, status="joined")
    src_dir = cfg.sources_dir / camp.id
    src_dir.mkdir(parents=True, exist_ok=True)
    src_file = src_dir / f"{clip_id}_src.mp4"
    if not src_file.exists():
        src_file.write_bytes(b"fake-source-bytes")
    src_sha = source_id or f"sha-{clip_id}"
    db.save_source(conn, Source(campaign_id=camp.id, path=str(src_file), sha256=src_sha))

    clip_dir = cfg.clips_dir / camp.id
    clip_dir.mkdir(parents=True, exist_ok=True)
    clip_file = clip_dir / f"{clip_id}.mp4"
    clip_file.write_bytes(b"fake-clip-bytes")
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256=src_sha,
        path=str(clip_file),
        duration_s=32.0,
        score=85.0,
        best_platform=platform,
        originality=["context_card"],
        caption_preset="bold",
        card_style="a",
        phash=f"ph-{clip_id}",
        caption_text=caption_text,
        hashtags=list(hashtags or []),
        title=title,
        segments=[{"start": 0.0, "end": 32.0}],
    )
    db.save_clip(conn, rec, status=status)
    return rec


def _clip_row_status(conn, clip_id: str) -> str:
    row = conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()
    assert row is not None, f"clip {clip_id} missing from clips table"
    return str(row["status"])


def _assert_never_held_or_excluded(conn, clip_id: str) -> None:
    assert _clip_row_status(conn, clip_id) == "ready"
    assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{clip_id}") is None
    assert db.kv_get(conn, f"exclude_reason:{clip_id}") is None


def _caption_body_lines(caption_text: str, preserved_lines: set[str]) -> list[str]:
    return [
        line.strip()
        for line in (caption_text or "").splitlines()
        if line.strip() and line.strip() not in preserved_lines
    ]


def test_cq9_unread_keeps_own_title_and_caption_line_without_cq1_or_cq3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-unread",
            title="Night Owl Podcast (YT only) | Viral Clips 2",
            brief_text="BRIEF_SECRET_991: talk about growth tactics.",
            required_tags=["#nightowl", "#ad"],
            ends_at=FAR_FUTURE,
        )
        own_title = "Elena Vance walked away from $42,000 in Seattle"
        own_line = "Elena Vance told Austin why she left $42,000 behind"
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-unread-1",
            title=own_title,
            caption_text=f"{own_line}\n\n#nightowl #ad",
            hashtags=["#nightowl", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        writer_calls: list[tuple[str, list[str]]] = []

        def spy_writer(w: str, k: list[str]) -> tuple[str, str]:
            writer_calls.append((w, list(k)))
            return ("Writer should not run", "Writer should not run")

        cc.check_clip(conn, cfg, rec.id, writer=spy_writer)

        assert writer_calls == [], "CQ1 must not run when words_of returns None"
        _assert_never_held_or_excluded(conn, rec.id)
        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert updated.title == own_title
        assert own_line in updated.caption_text
        assert "#nightowl #ad" in updated.caption_text
        assert "BRIEF_SECRET_991" not in updated.title
        assert "BRIEF_SECRET_991" not in updated.caption_text


def test_cq9_unread_through_check_stored_respects_limit_and_cleans_each_clip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-stored",
            title="Backyard Wildlife (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            ends_at=FAR_FUTURE,
        )
        r0 = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-s0",
            title=f"Elena Vance found $42,000 (YT only) {EM_DASH} nobody spoke",
            caption_text=f"Elena Vance hid the $42,000 map {EM_DASH} nobody moved\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        r1 = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-s1",
            title="Marcus Cole fixed the engine | Viral Clips 2 $4 CPM",
            caption_text="Marcus Cole raced back before noon [UGC] $15,000 budget\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        r2 = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-s2",
            title="Backyard Wildlife (YT only)",
            caption_text="Sora Takahashi heard the owl at midnight\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        writer_calls: list[tuple[str, list[str]]] = []

        def spy_writer(w: str, k: list[str]) -> tuple[str, str]:
            writer_calls.append((w, list(k)))
            return ("Bad rewrite", "Bad rewrite")

        first = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)
        second = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)
        third = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)

        assert (first, second, third) == (2, 1, 0)

        for cid in (r0.id, r1.id, r2.id):
            _assert_never_held_or_excluded(conn, cid)

        u0 = db.get_clip(conn, r0.id)
        u1 = db.get_clip(conn, r1.id)
        u2 = db.get_clip(conn, r2.id)
        assert u0 is not None and u1 is not None and u2 is not None

        assert "Elena Vance" in u0.title and "$42,000" in u0.title and "nobody spoke" in u0.title
        assert EM_DASH not in u0.title and "," in u0.title and "YT only" not in u0.title
        assert EM_DASH not in u0.caption_text and "nobody moved" in u0.caption_text

        assert "Marcus Cole fixed the engine" in u1.title
        assert "|" not in u1.title and "Viral Clips 2" not in u1.title and "CPM" not in u1.title
        assert "Marcus Cole raced back before noon" in u1.caption_text
        assert "UGC" not in u1.caption_text and "budget" not in u1.caption_text

        names_r2 = cc.names_of(conn, r2, camp)
        assert _fold(u2.title).strip() not in {
            _fold(camp.title).strip(),
            _fold("Backyard Wildlife (YT only)").strip(),
            _fold("Backyard Wildlife").strip(),
        }
        assert u2.title.strip() and cc.ok(u2.title, "", names_r2) is True
        assert "Sora Takahashi heard the owl at midnight" in u2.caption_text


def test_cq9_silent_empty_words_applies_cq5_unlike_unread_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp_named = make_campaign(
            id="cr-cq9-named",
            title="Pat Ridge | Viral Clips 2",
            required_tags=["#patridge"],
            ends_at=FAR_FUTURE,
        )
        camp_empty_k = make_campaign(
            id="cr-cq9-empty-k",
            title="(YT only)",
            required_tags=["#shorts"],
            ends_at=FAR_FUTURE,
        )

        own_title = "Elena Vance turned down $42,000 in Austin"
        own_line = "Elena Vance explained the $42,000 deal in Austin"

        c_unread = _seed_clip(
            conn, cfg, camp_named,
            clip_id="clip-cq9-none",
            title=own_title,
            caption_text=f"{own_line}\n\n#patridge",
            hashtags=["#patridge"],
        )
        c_silent = _seed_clip(
            conn, cfg, camp_named,
            clip_id="clip-cq9-empty",
            title=own_title,
            caption_text=f"{own_line}\n\n#patridge",
            hashtags=["#patridge"],
        )
        c_spaces = _seed_clip(
            conn, cfg, camp_named,
            clip_id="clip-cq9-spaces",
            title=own_title,
            caption_text=f"{own_line}\n\n#patridge",
            hashtags=["#patridge"],
        )
        c_empty_k_silent = _seed_clip(
            conn, cfg, camp_empty_k,
            clip_id="clip-cq9-empty-k-silent",
            title=own_title,
            caption_text=f"{own_line}\n\n#shorts",
            hashtags=["#shorts"],
            source_title="",
        )
        c_empty_k_unread = _seed_clip(
            conn, cfg, camp_empty_k,
            clip_id="clip-cq9-empty-k-unread",
            title=own_title,
            caption_text=f"{own_line}\n\n#shorts",
            hashtags=["#shorts"],
            source_title="",
        )

        words_map = {
            c_unread.id: None,
            c_silent.id: "",
            c_spaces.id: "   \n\t  ",
            c_empty_k_silent.id: "",
            c_empty_k_unread.id: None,
        }
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, clip: words_map[clip.id])

        for cid in words_map:
            cc.check_clip(conn, cfg, cid, writer=lambda _w, _k: None)
            _assert_never_held_or_excluded(conn, cid)

        # Unread (None) keeps its own title and caption line.
        u_unread = db.get_clip(conn, c_unread.id)
        assert u_unread is not None
        assert u_unread.title == own_title
        assert own_line in u_unread.caption_text

        u_empty_k_unread = db.get_clip(conn, c_empty_k_unread.id)
        assert u_empty_k_unread is not None
        assert u_empty_k_unread.title == own_title
        assert own_line in u_empty_k_unread.caption_text

        # Silent ("" and whitespace) must go through CQ5, dropping ungrounded names and numbers.
        names_named = cc.names_of(conn, c_silent, camp_named)
        for cid in (c_silent.id, c_spaces.id):
            u = db.get_clip(conn, cid)
            assert u is not None
            body = _caption_body_lines(u.caption_text, {"#patridge"})
            assert u.title.strip() and body
            assert cc.ok(u.title, "", names_named) is True
            assert cc.ok(" ".join(body), "", names_named) is True
            for forbidden in ("Elena", "Vance", "42,000", "Austin"):
                assert forbidden not in u.title
                assert forbidden not in " ".join(body)
            assert "#patridge" in u.caption_text

        # Silent with empty K(c) falls back to the bot's default line.
        names_empty = cc.names_of(conn, c_empty_k_silent, camp_empty_k)
        u_ek = db.get_clip(conn, c_empty_k_silent.id)
        assert u_ek is not None
        body_ek = _caption_body_lines(u_ek.caption_text, {"#shorts"})
        assert u_ek.title.strip() and body_ek
        assert cc.ok(u_ek.title, "", names_empty) is True
        assert cc.ok(" ".join(body_ek), "", names_empty) is True
        for forbidden in ("Elena", "Vance", "42,000", "Austin"):
            assert forbidden not in u_ek.title
            assert forbidden not in " ".join(body_ek)
        assert "#shorts" in u_ek.caption_text


def test_cq9_bare_title_falls_back_to_cq5_and_keeps_own_caption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-bare",
            title="I Cooked For a Monkey (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            ends_at=FAR_FUTURE,
        )
        own_line = "Elena Vance caught the raccoon opening the cooler"

        c_bare_title_raw = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-bare-title-raw",
            title="I Cooked For a Monkey (YT only)",
            caption_text=f"{own_line}\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        c_bare_title_clean = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-bare-title-clean",
            title="I Cooked For a Monkey",
            caption_text=f"{own_line}\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        c_labels_only = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-labels-only-title",
            title="(YT only) | Viral Clips 2",
            caption_text=f"{own_line}\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        names = cc.names_of(conn, c_bare_title_raw, camp)
        bare_set = {
            _fold("I Cooked For a Monkey (YT only) | Viral Clips 2").strip(),
            _fold("I Cooked For a Monkey (YT only)").strip(),
            _fold("I Cooked For a Monkey").strip(),
        }

        for cid in (c_bare_title_raw.id, c_bare_title_clean.id, c_labels_only.id):
            cc.check_clip(conn, cfg, cid, writer=lambda _w, _k: None)
            _assert_never_held_or_excluded(conn, cid)
            u = db.get_clip(conn, cid)
            assert u is not None
            assert u.title.strip()
            assert _fold(u.title).strip() not in bare_set
            assert "YT only" not in u.title
            assert cc.ok(u.title, "", names) is True
            assert own_line in u.caption_text
            assert "#wildlife #ad" in u.caption_text


def test_cq9_bare_caption_line_takes_clips_own_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-bare-cap",
            title="I Cooked For a Monkey (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            required_mentions=["@wildshow"],
            ends_at=FAR_FUTURE,
        )
        own_title = "Elena Vance watched the raccoon climb the fence"
        c_plain = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-bare-caption-plain",
            title=own_title,
            caption_text="I Cooked For a Monkey (YT only)\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )

        top_tags = "#wildlife #shorts"
        mention_line = "@wildshow"
        credit_line = "Credit: Wild Show Studio 42"
        ad_line = "Paid partnership with Wild Show."
        bottom_tags = "#ad #wildlife"
        preserved = [top_tags, mention_line, credit_line, ad_line, bottom_tags]
        c_cleaned = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-bare-caption-cleaned",
            title=f"Elena Vance checked the barn (YT only) {EM_DASH} nobody moved | Viral Clips 2 $4 CPM",
            caption_text="\n".join([
                top_tags,
                mention_line,
                "I Cooked For a Monkey",
                credit_line,
                ad_line,
                bottom_tags,
            ]),
            hashtags=["#wildlife", "#shorts", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        for cid in (c_plain.id, c_cleaned.id):
            cc.check_clip(conn, cfg, cid, writer=lambda _w, _k: None)
            _assert_never_held_or_excluded(conn, cid)

        # Bare caption line takes the clip's own title verbatim when already clean.
        u_plain = db.get_clip(conn, c_plain.id)
        assert u_plain is not None
        assert u_plain.title == own_title
        cap_body = _caption_body_lines(u_plain.caption_text, {"#wildlife #ad"})
        assert cap_body == [own_title]
        assert "YT only" not in u_plain.caption_text
        assert "#wildlife #ad" in u_plain.caption_text

        # Bare caption line surrounded by metadata takes the cleaned own title (CQ2 + long dashes as commas).
        u_cleaned = db.get_clip(conn, c_cleaned.id)
        assert u_cleaned is not None
        assert re.search(r"Elena Vance checked the barn\s*,\s*nobody moved", u_cleaned.title), u_cleaned.title
        for leaked in ("YT only", "Viral Clips 2", "|", "CPM", EM_DASH):
            assert leaked not in u_cleaned.title
            assert leaked not in u_cleaned.caption_text
        lines = u_cleaned.caption_text.splitlines()
        for exact_line in preserved:
            assert exact_line in lines
        cleaned_body = _caption_body_lines(u_cleaned.caption_text, set(preserved))
        assert cleaned_body == [u_cleaned.title]


def test_cq9_both_title_and_caption_line_bare_fall_back_to_cq5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-both-bare",
            title="I Cooked For a Monkey (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            required_mentions=["@wildshow"],
            ends_at=FAR_FUTURE,
        )
        camp_empty_k = make_campaign(
            id="cr-cq9-both-bare-empty-k",
            title="(YT only)",
            required_tags=["#shorts"],
            ends_at=FAR_FUTURE,
        )

        top_tags = "#wildlife #shorts"
        mention_line = "@wildshow"
        credit_line = "Credit: Wild Show Studio 42"
        ad_line = "Paid partnership with Wild Show."
        bottom_tags = "#ad #wildlife"
        preserved = [top_tags, mention_line, credit_line, ad_line, bottom_tags]

        c_raw_clean = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-both-bare-1",
            title="I Cooked For a Monkey (YT only)",
            caption_text="I Cooked For a Monkey\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        c_surrounded = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-both-bare-2",
            title="I Cooked For a Monkey",
            caption_text="\n".join([
                top_tags,
                mention_line,
                "I Cooked For a Monkey (YT only) | Viral Clips 2",
                credit_line,
                ad_line,
                bottom_tags,
            ]),
            hashtags=["#wildlife", "#shorts", "#ad"],
        )
        c_labels_only = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-both-bare-3",
            title="(YT only) | Viral Clips 2",
            caption_text="(YT only) $4 CPM\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        c_empty_k = _seed_clip(
            conn, cfg, camp_empty_k,
            clip_id="clip-cq9-both-bare-empty-k",
            title="(YT only)",
            caption_text="(YT only)\n\n#shorts",
            hashtags=["#shorts"],
            source_title="",
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        names = cc.names_of(conn, c_raw_clean, camp)
        bare_set = {
            _fold("I Cooked For a Monkey (YT only) | Viral Clips 2").strip(),
            _fold("I Cooked For a Monkey (YT only)").strip(),
            _fold("I Cooked For a Monkey").strip(),
        }

        for cid, keep in (
            (c_raw_clean.id, {"#wildlife #ad"}),
            (c_surrounded.id, set(preserved)),
            (c_labels_only.id, {"#wildlife #ad"}),
        ):
            cc.check_clip(conn, cfg, cid, writer=lambda _w, _k: None)
            _assert_never_held_or_excluded(conn, cid)
            u = db.get_clip(conn, cid)
            assert u is not None
            body = _caption_body_lines(u.caption_text, keep)
            assert u.title.strip() and body
            assert _fold(u.title).strip() not in bare_set
            assert _fold(" ".join(body)).strip() not in bare_set
            for leaked in ("YT only", "Viral Clips 2", "|", "CPM"):
                assert leaked not in u.title
                assert leaked not in u.caption_text
            assert cc.ok(u.title, "", names) is True
            assert cc.ok(" ".join(body), "", names) is True
            lines = u.caption_text.splitlines()
            for exact_line in keep:
                assert exact_line in lines

            # Running a second time changes nothing (CQ8 + CQ9).
            cc.check_clip(conn, cfg, cid, writer=lambda _w, _k: None)
            u2 = db.get_clip(conn, cid)
            assert u2 is not None
            assert (u2.title, u2.caption_text, u2.hashtags) == (u.title, u.caption_text, u.hashtags)

        # Both bare with empty K(c) -> CQ5 supplies the bot's default line for both.
        names_empty = cc.names_of(conn, c_empty_k, camp_empty_k)
        cc.check_clip(conn, cfg, c_empty_k.id, writer=lambda _w, _k: None)
        _assert_never_held_or_excluded(conn, c_empty_k.id)
        u_ek = db.get_clip(conn, c_empty_k.id)
        assert u_ek is not None
        ek_body = _caption_body_lines(u_ek.caption_text, {"#shorts"})
        assert u_ek.title.strip() and ek_body
        assert "YT only" not in u_ek.title and "YT only" not in u_ek.caption_text
        assert cc.ok(u_ek.title, "", names_empty) is True
        assert cc.ok(" ".join(ek_body), "", names_empty) is True
        assert "#shorts" in u_ek.caption_text


def test_cq9_strips_campaign_labels_while_preserving_clips_own_words(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-labels",
            title="Night Owl Podcast (YT only) [UGC] | Viral Clips 2",
            required_tags=["#nightowl", "#ad"],
            ends_at=FAR_FUTURE,
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-labels-1",
            title="Elena Vance built a boat (YT only) [UGC] | Viral Clips 2 $4 CPM $15,000 budget",
            caption_text=(
                "Elena Vance launched the boat (US only) | Viral Clips 2 $3.50 CPM $20,000 budget"
                "\n\n#nightowl #ad"
            ),
            hashtags=["#nightowl", "#ad"],
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)

        cc.check_clip(conn, cfg, rec.id, writer=lambda _w, _k: None)

        _assert_never_held_or_excluded(conn, rec.id)
        u = db.get_clip(conn, rec.id)
        assert u is not None
        for leaked in ("(YT only)", "YT only", "[UGC]", "UGC", "(US only)", "US only", "|", "Viral Clips 2", "CPM", "budget"):
            assert leaked not in u.title
            assert leaked not in u.caption_text
        assert "Elena Vance built a boat" in u.title
        assert "Elena Vance launched the boat" in u.caption_text
        assert "#nightowl #ad" in u.caption_text


@pytest.mark.parametrize("dash", [EM_DASH, EN_DASH], ids=["em_dash", "en_dash"])
def test_cq9_turns_long_dashes_into_commas_in_title_and_caption_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dash: str,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-dash",
            title="Night Owl Podcast",
            required_tags=["#nightowl"],
            ends_at=FAR_FUTURE,
        )
        r_spaced = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-dash-spaced",
            title=f"Elena Vance opened the box {dash} nobody spoke",
            caption_text=f"Elena Vance checked the ledger {dash} the page was torn\n\n#nightowl",
            hashtags=["#nightowl"],
        )
        r_tight = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-dash-tight",
            title=f"Elena Vance froze{dash}the microphone dropped",
            caption_text=f"Marcus Cole stepped back{dash}every light went out\n\n#nightowl",
            hashtags=["#nightowl"],
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)

        cc.check_clip(conn, cfg, r_spaced.id, writer=lambda _w, _k: None)
        cc.check_clip(conn, cfg, r_tight.id, writer=lambda _w, _k: None)

        u_spaced = db.get_clip(conn, r_spaced.id)
        u_tight = db.get_clip(conn, r_tight.id)
        assert u_spaced is not None and u_tight is not None

        for u in (u_spaced, u_tight):
            _assert_never_held_or_excluded(conn, u.id)
            assert EM_DASH not in u.title and EN_DASH not in u.title
            assert EM_DASH not in u.caption_text and EN_DASH not in u.caption_text
            assert "#nightowl" in u.caption_text

        assert re.search(r"Elena Vance opened the box\s*,\s*nobody spoke", u_spaced.title), u_spaced.title
        assert re.search(r"Elena Vance checked the ledger\s*,\s*the page was torn", u_spaced.caption_text), u_spaced.caption_text
        assert re.search(r"Elena Vance froze\s*,\s*the microphone dropped", u_tight.title), u_tight.title
        assert re.search(r"Marcus Cole stepped back\s*,\s*every light went out", u_tight.caption_text), u_tight.caption_text


def test_cq9_caption_line_surrounded_by_tags_mentions_credit_and_ad_lines_stay_exact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-surround",
            title="I Cooked For a Monkey (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            required_mentions=["@wildshow"],
            ends_at=FAR_FUTURE,
        )

        top_tags = "#wildlife #backyard #shorts"
        top_mentions = "@wildshow @patridge"
        credit_line = "Credit: Wild Show Studio 42"
        link_line = "Full episode: https://example.com/ep-99"
        ad_line = "Paid partnership with Wild Show."
        ad_line_2 = "Ad: Sponsored by Acme 2026"
        bottom_mentions = "@sponsorbrand"
        bottom_tags = "#ad #sponsored #wildlife"
        preserved = [
            top_tags,
            top_mentions,
            credit_line,
            link_line,
            ad_line,
            ad_line_2,
            bottom_mentions,
            bottom_tags,
        ]

        middle_own = f"Elena Vance spotted the raccoon (YT only) {EM_DASH} nobody moved | Viral Clips 2 $5 CPM"
        caption_own = "\n".join([
            top_tags,
            top_mentions,
            "",
            middle_own,
            "",
            credit_line,
            link_line,
            ad_line,
            ad_line_2,
            bottom_mentions,
            bottom_tags,
        ])

        tags = ["#wildlife", "#backyard", "#shorts", "#ad", "#sponsored"]
        r_own = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-surround-own",
            title="Elena Vance spotted the raccoon in the yard",
            caption_text=caption_own,
            hashtags=tags,
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        cc.check_clip(conn, cfg, r_own.id, writer=lambda _w, _k: None)

        u_own = db.get_clip(conn, r_own.id)
        assert u_own is not None
        _assert_never_held_or_excluded(conn, u_own.id)
        lines = u_own.caption_text.splitlines()
        for exact_line in preserved:
            assert exact_line in lines, f"missing exact preserved line {exact_line!r} in {lines!r}"
        assert u_own.hashtags == tags
        assert "YT only" not in u_own.caption_text
        assert "Viral Clips 2" not in u_own.caption_text
        assert "CPM" not in u_own.caption_text
        assert EM_DASH not in u_own.caption_text
        assert re.search(
            r"Elena Vance spotted the raccoon\s*,\s*nobody moved",
            u_own.caption_text,
        ), u_own.caption_text
        assert u_own.title == "Elena Vance spotted the raccoon in the yard"


def test_cq9_running_check_twice_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq9-idem",
            title="I Cooked For a Monkey (YT only) | Viral Clips 2",
            required_tags=["#wildlife", "#ad"],
            required_mentions=["@wildshow"],
            ends_at=FAR_FUTURE,
        )
        c1 = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-idem-1",
            title=f"Elena Vance found $42,000 (YT only) {EM_DASH} nobody spoke | Viral Clips 2",
            caption_text=(
                "#wildlife\n"
                f"Elena Vance hid the key (YT only) {EM_DASH} nobody moved\n"
                "Credit: Wild Show\n"
                "@wildshow\n"
                "Paid partnership with Wild Show.\n"
                "#ad"
            ),
            hashtags=["#wildlife", "#ad"],
        )
        c2 = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-idem-2",
            title="I Cooked For a Monkey (YT only)",
            caption_text="Marcus Cole laughed when the timer rang\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        c3 = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-idem-3",
            title="Sora Takahashi dropped the lens cap",
            caption_text="Sora Takahashi caught it before it hit the floor\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        writer_calls = 0

        def spy_writer(_w: str, _k: list[str]) -> None:
            nonlocal writer_calls
            writer_calls += 1
            return None

        for cid in (c1.id, c2.id, c3.id):
            cc.check_clip(conn, cfg, cid, writer=spy_writer)
            first = db.get_clip(conn, cid)
            assert first is not None
            _assert_never_held_or_excluded(conn, cid)

            cc.check_clip(conn, cfg, cid, writer=spy_writer)
            second = db.get_clip(conn, cid)
            assert second is not None
            assert second.title == first.title
            assert second.caption_text == first.caption_text
            assert second.hashtags == first.hashtags
            _assert_never_held_or_excluded(conn, cid)

        # Also check running check_stored twice on fresh unread clips.
        s1 = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-idem-s1",
            title=f"Devon Brooks checked the lock {EM_DASH} it was open (YT only)",
            caption_text="Devon Brooks walked inside slowly\n\nCredit: Wild Show\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        s2 = _seed_clip(
            conn, cfg, camp,
            clip_id="clip-cq9-idem-s2",
            title="I Cooked For a Monkey",
            caption_text="Nadia Patel stayed completely quiet\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
        )
        n1 = cc.check_stored(conn, cfg, writer=spy_writer, limit=10)
        assert n1 == 2
        snap1 = {cid: db.get_clip(conn, cid) for cid in (s1.id, s2.id)}

        n2 = cc.check_stored(conn, cfg, writer=spy_writer, limit=10)
        assert n2 == 0
        for cid in (s1.id, s2.id):
            after = db.get_clip(conn, cid)
            before = snap1[cid]
            assert after is not None and before is not None
            assert after.title == before.title
            assert after.caption_text == before.caption_text
            assert after.hashtags == before.hashtags
            _assert_never_held_or_excluded(conn, cid)

        assert writer_calls == 0


@seed(SEED)
@settings(max_examples=40, **PROP_SETTINGS)
@given(
    base_campaign=st.sampled_from([
        "I Cooked For a Monkey",
        "Night Owl Show",
        "Pat Ridge",
        "Fast Lane Gaming",
        "Backyard Wildlife",
    ]),
    bracket=st.sampled_from([
        "(YT only)",
        "[UGC]",
        "(US only)",
        "(UK)",
        "(TikTok)",
        "[Shorts]",
    ]),
    pipe_tail=st.sampled_from([
        "Viral Clips 2",
        "Season 4 Clips",
        "Paid Bounty",
        "Official Cuts",
    ]),
    money=st.sampled_from([
        "$3 CPM",
        "$4.50 CPM",
        "$10,000 budget",
        "$25,000 budget",
    ]),
    person=st.sampled_from([
        "Elena Vance",
        "Marcus Cole",
        "Sora Takahashi",
        "Devon Brooks",
        "Nadia Patel",
    ]),
    amount=st.integers(min_value=1200, max_value=89000),
    action=st.sampled_from([
        "found the brass key",
        "dropped the ledger",
        "opened the vault",
        "fixed the camera",
    ]),
    cap_action=st.sampled_from([
        "checked the side door",
        "caught the falling mic",
        "turned off the siren",
        "locked the back gate",
    ]),
    tail=st.sampled_from([
        "nobody moved",
        "the room froze",
        "everyone stared",
        "all lights failed",
    ]),
    dash=st.sampled_from([EM_DASH, EN_DASH]),
    combo=st.sampled_from([
        "own_own",
        "own_bare",
        "bare_own",
        "bare_bare",
    ]),
    own_title_style=st.sampled_from([
        "plain",
        "labels",
        "dash",
        "dash_labels",
    ]),
    bare_style=st.sampled_from([
        "raw",
        "clean",
    ]),
    own_cap_style=st.sampled_from([
        "plain",
        "dash_labels",
    ]),
)
def test_cq9_property_generated_unread_titles_follow_cq9_and_stay_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_campaign: str,
    bracket: str,
    pipe_tail: str,
    money: str,
    person: str,
    amount: int,
    action: str,
    cap_action: str,
    tail: str,
    dash: str,
    combo: str,
    own_title_style: str,
    bare_style: str,
    own_cap_style: str,
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp_title = f"{base_campaign} {bracket} | {pipe_tail}"
        camp = make_campaign(
            id="cr-cq9-prop",
            title=camp_title,
            required_tags=["#clip", "#ad"],
            required_mentions=["@hostchannel"],
            ends_at=FAR_FUTURE,
        )

        title_is_own = combo.startswith("own_")
        cap_is_own = combo.endswith("_own")
        bare_text = camp_title if bare_style == "raw" else base_campaign

        if title_is_own:
            if own_title_style == "plain":
                raw_title = f"{person} {action} for ${amount:,}"
            elif own_title_style == "labels":
                raw_title = f"{person} {action} for ${amount:,} {bracket} | {pipe_tail} {money}"
            elif own_title_style == "dash":
                raw_title = f"{person} {action} {dash} {tail}"
            else:
                raw_title = f"{person} {action} {dash} {tail} {bracket} {money}"
        else:
            raw_title = bare_text

        top_tags = "#clip #shorts"
        credit_line = "Credit: Host Channel 99"
        mention_line = "@hostchannel"
        ad_line = "Paid partnership with Host Channel."
        bottom_tags = "#ad #clip"
        preserved = [top_tags, credit_line, mention_line, ad_line, bottom_tags]

        if cap_is_own:
            if own_cap_style == "plain":
                cap_line = f"{person} {cap_action} before noon"
            else:
                cap_line = f"{person} {cap_action} {dash} {tail} {bracket}"
        else:
            cap_line = bare_text

        caption_text = "\n".join([
            top_tags,
            cap_line,
            credit_line,
            mention_line,
            ad_line,
            bottom_tags,
        ])

        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq9-prop-1",
            title=raw_title,
            caption_text=caption_text,
            hashtags=["#clip", "#shorts", "#ad"],
        )

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: None)
        writer_calls = 0

        def spy_writer(_w: str, _k: list[str]) -> None:
            nonlocal writer_calls
            writer_calls += 1
            return None

        cc.check_clip(conn, cfg, rec.id, writer=spy_writer)
        first = db.get_clip(conn, rec.id)
        assert first is not None
        _assert_never_held_or_excluded(conn, rec.id)
        assert writer_calls == 0

        # CQ2 labels never leak and no long dashes remain.
        for leaked in (bracket, pipe_tail, "|", "CPM", "budget", EM_DASH, EN_DASH):
            assert leaked not in first.title
            assert leaked not in first.caption_text

        # Preserved metadata lines stay byte-for-byte identical.
        cap_lines = first.caption_text.splitlines()
        for exact_line in preserved:
            assert exact_line in cap_lines

        names = cc.names_of(conn, rec, camp)
        bare_set = {
            _fold(camp_title).strip(),
            _fold(base_campaign).strip(),
        }
        cap_body = _caption_body_lines(first.caption_text, set(preserved))
        assert cap_body, f"expected non-empty caption line for combo={combo}"

        # Title check across all four combinations.
        if title_is_own:
            assert person in first.title
            assert action in first.title
            if own_title_style in ("plain", "labels"):
                assert f"${amount:,}" in first.title
            else:
                assert "," in first.title
                assert tail in first.title
        else:
            assert first.title.strip()
            assert _fold(first.title).strip() not in bare_set
            assert cc.ok(first.title, "", names) is True

        # Caption line check across all four combinations.
        if cap_is_own:
            if own_cap_style == "plain":
                assert f"{person} {cap_action} before noon" in " ".join(cap_body)
            else:
                assert re.search(
                    rf"{re.escape(person)}\s+{re.escape(cap_action)}\s*,\s*{re.escape(tail)}",
                    " ".join(cap_body),
                )
        elif title_is_own:
            # Bare caption line with clip's own title takes the clip's own title.
            assert cap_body == [first.title]
        else:
            # Both bare -> CQ5 supplies the caption line too.
            assert _fold(" ".join(cap_body)).strip() not in bare_set
            assert cc.ok(" ".join(cap_body), "", names) is True

        # Idempotent on second check (CQ8 + CQ9).
        cc.check_clip(conn, cfg, rec.id, writer=spy_writer)
        second = db.get_clip(conn, rec.id)
        assert second is not None
        assert second.title == first.title
        assert second.caption_text == first.caption_text
        assert second.hashtags == first.hashtags
        _assert_never_held_or_excluded(conn, rec.id)
