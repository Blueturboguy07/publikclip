"""Independent tests for rules CQ1 to CQ8: titles and captions checked without a hold.

Written strictly from autoclip/docs/INVARIANTS.md (section CQ1 to CQ8) and the
public contract of autoclip.captioncheck. Uses real autoclip database helpers
with a temporary AUTOCLIP_HOME; fakes only the language model (writer / words_of)
and the clock.
"""
from __future__ import annotations

import io
import itertools
import json
import re
import sqlite3
import unicodedata
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import cli, config, db, loop
from autoclip.types import Campaign, ClipRecord, Source
from conftest import iso as fmt_iso
from conftest import make_campaign
from loopkit import install_post_spy

SEED = 20261229
NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=30)
FAR_FUTURE = "2030-06-30T00:00:00+00:00"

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

_TOKEN_STRIP = " \t\r\n.,;:!?\"'()[]{}<>~`*/\\|-"


def _cc():
    """Import the public autoclip.captioncheck module on demand."""
    from autoclip import captioncheck

    return captioncheck


def _fold(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text or "")
    no_marks = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return no_marks.casefold()


def _word_tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw in str(text or "").split():
        cleaned = _fold(raw).strip(_TOKEN_STRIP)
        if cleaned:
            out.append(cleaned)
    return out


def _is_contiguous_subsequence(sub: list[str], full: list[str]) -> bool:
    if not sub or len(sub) > len(full):
        return False
    n = len(sub)
    return any(full[i : i + n] == sub for i in range(len(full) - n + 1))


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
    accounts: list[dict[str, Any]] | None = None,
    now: datetime = NOW,
) -> tuple[Path, config.Config, sqlite3.Connection]:
    _freeze_clock(monkeypatch, now)
    home = base_dir / "autoclip_home"
    pk_home = base_dir / "publikclip_home"
    home.mkdir(parents=True, exist_ok=True)
    pk_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk_home))
    acct_list = accounts or [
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
    conn: sqlite3.Connection,
    cfg: config.Config,
    campaign: Campaign,
    *,
    clip_id: str,
    title: str,
    caption_text: str,
    hashtags: list[str] | None = None,
    status: str = "ready",
    campaign_status: str = "joined",
    exclude_reason: str | None = None,
    evidence: dict[str, Any] | None = None,
    score_summary: str | None = None,
    job_id: str | None = None,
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

    if evidence is not None:
        clip_path.with_suffix(".evidence.json").write_text(
            json.dumps(evidence, indent=1),
            encoding="utf-8",
        )
    if job_id is not None and score_summary is not None:
        job_dir = cfg.clip_jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "score.json").write_text(
            json.dumps({"job_id": job_id, "clips": [{"clip": 0, "summary": score_summary, "mode": "spoken"}]}),
            encoding="utf-8",
        )
        (job_dir / "render.json").write_text(
            json.dumps({"job_id": job_id, "outputs": [{"clip": 0, "path": str(clip_path)}]}),
            encoding="utf-8",
        )

    rec = ClipRecord(
        id=clip_id,
        campaign_id=campaign.id,
        source_sha256=src_sha,
        path=str(clip_path),
        duration_s=32.0,
        score=85.0,
        best_platform=campaign.platforms[0] if campaign.platforms else "instagram",
        originality=["context_card"],
        caption_preset="bold",
        card_style="a",
        phash=f"ph-{clip_id}",
        caption_text=caption_text,
        hashtags=list(hashtags or ["#acme"]),
        title=title,
        segments=[{"start": 0.0, "end": 32.0}],
        job_id=job_id,
        clip_index=0 if job_id is not None else None,
    )
    db.save_clip(conn, rec, status=status, exclude_reason=exclude_reason)
    return rec


def _clip_row_status(conn: sqlite3.Connection, clip_id: str) -> str:
    row = conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()
    assert row is not None, f"missing clip row {clip_id}"
    return str(row["status"])


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), out.getvalue(), err.getvalue()


# ===========================================================================
# Example tests: CQ1 to CQ5 (pure contract + realistic clips and people)
# ===========================================================================


def test_cq1_skunk_clip_writer_receives_only_final_cut_and_names_not_brief_or_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        skunk_words = (
            "A skunk wandered right into the backyard and stole the entire picnic basket "
            "before anyone moved."
        )
        camp = make_campaign(
            id="cr-monkey-skunk",
            title="I Cooked For a Monkey (YT only)",
            brief_text=(
                "BRIEF_SECRET_771 Chef Marcus cooks banana stew for a monkey in Austin. "
                "Budget $15,000, $4 CPM, YT only."
            ),
            platforms=["youtube"],
            required_tags=["#wildlife"],
            required_mentions=[],
            ends_at=FAR_FUTURE,
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-skunk-1",
            title="I Cooked For a Monkey (YT only)",
            caption_text="Chef Marcus cooked banana stew for a monkey (YT only)\n\n#wildlife #ad",
            hashtags=["#wildlife", "#ad"],
            evidence={"summary": "SCORE_SECRET_882 Chef Marcus feeds a monkey banana stew"},
            score_summary="SCORE_SECRET_882 Chef Marcus feeds a monkey banana stew",
            job_id="job-skunk-1",
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: skunk_words if c.id == rec.id else None)

        seen_calls: list[tuple[str, list[str]]] = []

        def spy_writer(words: str, names: list[str]) -> tuple[str, str]:
            seen_calls.append((words, list(names)))
            return (
                "A skunk stole the whole picnic basket",
                "A skunk wandered into the backyard and stole the entire picnic basket.",
            )

        cc.check_clip(conn, cfg, rec.id, writer=spy_writer)

        assert len(seen_calls) == 1
        got_words, got_names = seen_calls[0]
        assert "skunk" in got_words.lower()
        assert "picnic basket" in got_words.lower()
        joined_inputs = got_words + " " + " ".join(got_names)
        for forbidden in ("BRIEF_SECRET_771", "SCORE_SECRET_882", "Chef Marcus", "banana stew", "YT only", "CPM"):
            assert forbidden not in joined_inputs

        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert updated.title == "A skunk stole the whole picnic basket"
        assert _lead_line(updated.caption_text) == "A skunk wandered into the backyard and stole the entire picnic basket."
        assert "#wildlife" in updated.caption_text
        assert "#ad" in updated.caption_text


def test_cq1_names_of_extracts_clean_names_without_brief_or_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-pat-ridge",
            title="Pat Ridge | Viral Clips 2",
            brief_text="BRIEF_ONLY_TOKEN_442 Mention SecretSponsorCorp for $5 CPM and $20,000 budget [UGC].",
            platforms=["instagram", "youtube"],
            ends_at=FAR_FUTURE,
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-pat-1",
            title="Old title",
            caption_text="Old caption\n\n#acme",
        )
        names = cc.names_of(conn, rec, camp)
        assert isinstance(names, list)
        joined = " ".join(names)
        assert "Pat Ridge" in joined
        for leaked in ("Viral Clips 2", "|", "BRIEF_ONLY_TOKEN_442", "SecretSponsorCorp", "CPM", "budget", "UGC"):
            assert leaked not in joined


def test_cq2_clean_labels_strips_brackets_pipe_and_cpm_budget() -> None:
    cc = _cc()
    titles = [
        "I Cooked For a Monkey (YT only)",
        "Pat Ridge | Viral Clips 2",
        "Night Owl Podcast [UGC] (US only) $3 CPM $10,000 budget",
    ]
    cleaned_monkey = cc.clean_labels("Skunk stole lunch (YT only)", titles)
    assert "(YT only)" not in cleaned_monkey
    assert "YT only" not in cleaned_monkey
    assert "Skunk stole lunch" in cleaned_monkey

    cleaned_pat = cc.clean_labels("Pat Ridge | Viral Clips 2 breaks down the play", titles)
    assert "Viral Clips 2" not in cleaned_pat
    assert "|" not in cleaned_pat
    assert "Pat Ridge" in cleaned_pat

    cleaned_money = cc.clean_labels("Wild clip [UGC] (US only) $3 CPM $10,000 budget", titles)
    for bad in ("[UGC]", "UGC", "(US only)", "US only", "$3 CPM", "CPM", "$10,000 budget", "budget"):
        assert bad not in cleaned_money


def test_cq2_settle_blocks_bare_campaign_title_and_label_leaks() -> None:
    cc = _cc()
    skunk_words = "A skunk walked straight past the grill and carried away the picnic basket."
    titles = ["I Cooked For a Monkey (YT only)", "Pat Ridge | Viral Clips 2"]

    def bad_bare_title_writer(_w: str, _k: list[str]) -> tuple[str, str]:
        return ("I Cooked For a Monkey (YT only)", "Pat Ridge | Viral Clips 2 $4 CPM $25,000 budget [UGC]")

    title, caption = cc.settle(skunk_words, ["Pat Ridge"], titles, bad_bare_title_writer)
    assert _fold(title).strip() != _fold("I Cooked For a Monkey (YT only)").strip()
    assert _fold(title).strip() != _fold("I Cooked For a Monkey").strip()
    for text in (title, caption):
        for leaked in ("(YT only)", "YT only", "Viral Clips 2", "|", "[UGC]", "CPM", "budget"):
            assert leaked not in text
    assert cc.ok(title, skunk_words, ["Pat Ridge"])
    assert cc.ok(caption, skunk_words, ["Pat Ridge"])


def test_cq3_numbers_sixteen_million_matches_16000000_and_rejects_60_million() -> None:
    cc = _cc()
    podcast_words = "He walked away from sixteen million dollars on the table that afternoon."
    assert cc.ok("He walked away from $16,000,000 on the table", podcast_words, []) is True
    assert cc.ok("He walked away from 16 million on the table", podcast_words, []) is True
    assert cc.ok("He walked away from $60 million on the table", podcast_words, []) is False
    assert cc.ok("He walked away from $160,000 on the table", podcast_words, []) is False

    short_words = "They raised 16 million in one weekend."
    assert cc.ok("They raised 16,000,000 in one weekend", short_words, []) is True
    assert cc.ok("They raised 60,000,000 in one weekend", short_words, []) is False


def test_cq3_number_inside_campaign_name_allowed_other_numbers_rejected() -> None:
    cc = _cc()
    words = "The pit stop lasted four seconds from start to finish."
    names = ["Formula 1", "Blink-182"]
    assert cc.ok("Formula 1 pit stop lasted 4 seconds", words, names) is True
    assert cc.ok("Blink-182 stage stop lasted 4 seconds", words, names) is True
    assert cc.ok("Formula 2 pit stop lasted 4 seconds", words, names) is False
    assert cc.ok("Formula 1 pit stop lasted 9 seconds", words, names) is False


def test_cq3_names_speaker_says_and_campaign_only_names() -> None:
    cc = _cc()
    spoken = "maya lin told everyone in seattle the real reason the studio closed."
    assert cc.ok("Maya Lin told Seattle why the studio closed", spoken, []) is True
    assert cc.ok("Maya Lin's point about Seattle!", spoken, []) is True
    assert cc.ok("Elena Vance told Seattle why the studio closed", spoken, []) is False

    game_words = "Nobody expected that final boss to fall on the first try."
    game_names = ["Pat Ridge", "Elden Ring"]
    assert cc.ok("Pat Ridge beat the Elden Ring boss on the first try", game_words, game_names) is True
    assert cc.ok("Pat Ridge beat the Valorant boss on the first try", game_words, game_names) is False


def test_cq3_names_with_accents_case_and_punctuation() -> None:
    cc = _cc()
    words_ascii = "jose and zoe met beyonce outside cafe rene in sao paulo last night."
    assert cc.ok("José and Zoë met Beyoncé at Café René in São Paulo!", words_ascii, []) is True

    words_plain = "They walked out on stage together while the crowd cheered."
    names_accented = ["José Álvarez", "Beyoncé"]
    assert cc.ok("Jose Alvarez's moment with Beyonce on stage", words_plain, names_accented) is True
    assert cc.ok("François walked out on stage with Beyonce", words_plain, names_accented) is False


def test_cq3_text_in_capitals_and_sentence_start_common_english_vs_proper_names() -> None:
    cc = _cc()
    words = "he dropped the pan right on the kitchen floor."
    assert cc.ok("Nobody saw that coming. Honestly it broke the room.", words, []) is True
    assert cc.ok("WAIT UNTIL THE END HE DROPPED THE PAN", words, []) is True
    assert cc.ok("Zorblax dropped the pan on the floor.", words, []) is False
    assert cc.ok("ZORBLAX DROPPED THE PAN", words, []) is False

    words_with_term = "the zorblax machine stopped working right away."
    assert cc.ok("ZORBLAX STOPPED WORKING", words_with_term, []) is True


def test_cq4_retry_once_on_failure_and_accept_valid_second_try() -> None:
    cc = _cc()
    words = "He walked away from sixteen million dollars on the table that afternoon."
    calls = 0

    def flaky_writer(_w: str, _k: list[str]) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ("He walked away from $60 million", "He left $60 million on the table.")
        return ("He walked away from $16,000,000", "He walked away from $16,000,000 on the table.")

    title, caption = cc.settle(words, [], ["Daily Founder Podcast"], flaky_writer)
    assert calls == 2
    assert title == "He walked away from $16,000,000"
    assert caption == "He walked away from $16,000,000 on the table."


def test_cq4_writer_fails_nonsense_or_repeats_wrong_twice_falls_back_to_quote() -> None:
    cc = _cc()
    words = (
        "A skunk wandered into the yard. Everyone stood frozen while it dragged "
        "the picnic basket under the wooden deck."
    )
    w_tokens = _word_tokens(words)

    repeat_calls = 0

    def repeat_wrong(_w: str, _k: list[str]) -> tuple[str, str]:
        nonlocal repeat_calls
        repeat_calls += 1
        return ("Chef Marcus lost $60 million", "Chef Marcus lost $60 million in Austin.")

    t1, c1 = cc.settle(words, [], ["I Cooked For a Monkey (YT only)"], repeat_wrong)
    assert repeat_calls <= 2

    def returns_none(_w: str, _k: list[str]):
        return None

    t2, c2 = cc.settle(words, [], ["I Cooked For a Monkey (YT only)"], returns_none)

    def returns_nonsense(_w: str, _k: list[str]) -> tuple[str, str]:
        return ("   ", "### !!!")

    t3, c3 = cc.settle(words, [], ["I Cooked For a Monkey (YT only)"], returns_nonsense)

    def raises_error(_w: str, _k: list[str]) -> tuple[str, str]:
        raise RuntimeError("language model unavailable")

    t4, c4 = cc.settle(words, [], ["I Cooked For a Monkey (YT only)"], raises_error)

    for title, caption in ((t1, c1), (t2, c2), (t3, c3), (t4, c4)):
        assert 0 < len(title) <= 69
        assert 0 < len(caption) <= 150
        assert _is_contiguous_subsequence(_word_tokens(title), w_tokens)
        assert _is_contiguous_subsequence(_word_tokens(caption), w_tokens)
        assert cc.ok(title, words, []) is True
        assert cc.ok(caption, words, []) is True


def test_cq4_quote_sentence_clause_cut_and_very_long_unpunctuated_speech() -> None:
    cc = _cc()
    sentence_words = (
        "A skunk crept under the fence. Everyone froze while it grabbed the sandwich, "
        "and then it vanished into the bushes."
    )
    q_sent = cc.quote(sentence_words, 69)
    assert 0 < len(q_sent) <= 69
    assert q_sent.rstrip().endswith(".")
    assert _is_contiguous_subsequence(_word_tokens(q_sent), _word_tokens(sentence_words))
    assert cc.ok(q_sent, sentence_words, []) is True

    clause_words = (
        "He walked away from sixteen million dollars, and nobody in the room believed "
        "what happened next for the rest of the evening"
    )
    q_clause = cc.quote(clause_words, 69)
    assert 0 < len(q_clause) <= 69
    assert _word_tokens(q_clause) == _word_tokens("He walked away from sixteen million dollars")
    assert cc.ok(q_clause, clause_words, []) is True

    base_phrase = (
        "we walked down the long hallway past the studio doors talking about how the team "
        "built the whole engine from scratch without stopping to sleep or slow down"
    )
    long_unpunctuated = " ".join([base_phrase] * 20)
    assert len(long_unpunctuated.split()) > 400
    for lim in (69, 150):
        q_long = cc.quote(long_unpunctuated, lim)
        assert 0 < len(q_long) <= lim
        assert _is_contiguous_subsequence(_word_tokens(q_long), _word_tokens(long_unpunctuated))
        assert cc.ok(q_long, long_unpunctuated, []) is True


def test_cq5_silent_gameplay_clip_with_k_and_with_empty_k() -> None:
    cc = _cc()
    k_names = ["Rocket League", "Pat Ridge"]
    camp_titles = ["Pat Ridge | Viral Clips 2"]

    def hallucinating_writer(_w: str, _k: list[str]) -> tuple[str, str]:
        return ("Ninja hit a 999 IQ Fortnite shot", "Ninja clutched in Fortnite | Viral Clips 2")

    t_k, c_k = cc.settle("", k_names, camp_titles, hallucinating_writer)
    assert t_k and c_k
    assert cc.ok(t_k, "", k_names) is True
    assert cc.ok(c_k, "", k_names) is True
    for text in (t_k, c_k):
        for forbidden in ("Ninja", "Fortnite", "999", "Viral Clips 2"):
            assert forbidden not in text

    t_k_none, c_k_none = cc.settle("   \n  ", k_names, camp_titles, lambda _w, _k: None)
    assert t_k_none and c_k_none
    assert cc.ok(t_k_none, "", k_names) is True
    assert cc.ok(c_k_none, "", k_names) is True

    for writer in (hallucinating_writer, lambda _w, _k: None, lambda _w, _k: ("Some random clip", "Watch this")):
        t_empty, c_empty = cc.settle("", [], [], writer, default_line="Clip")
        assert t_empty == "Clip"
        assert c_empty == "Clip"

    t_custom, c_custom = cc.settle("", [], [], lambda _w, _k: None, default_line="Gameplay clip")
    assert t_custom == "Gameplay clip"
    assert c_custom == "Gameplay clip"


# ===========================================================================
# Example tests: Real DB + temp AUTOCLIP_HOME + fake LLM and clock
# (Preamble preservation, CQ6, CQ7, CQ8, CLI)
# ===========================================================================


def test_preamble_required_hashtags_mentions_links_credits_and_ad_labels_survive_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        words = "He walked away from sixteen million dollars on the table that afternoon."
        camp = make_campaign(
            id="cr-nightowl",
            title="Night Owl Podcast (YT only) | Viral Clips 2",
            brief_text="Always include Credit: Night Owl Podcast and Paid partnership with Night Owl.",
            platforms=["instagram", "youtube"],
            required_tags=["#nightowl", "#ad"],
            required_mentions=["@nightowlpod", "@patridge"],
            ends_at=FAR_FUTURE,
        )
        original_caption = (
            "Chef Marcus cooked for a monkey (YT only) for $60 million\n\n"
            "Credit: Night Owl Podcast\n"
            "Full episode: https://example.com/ep-42\n"
            "Paid partnership with Night Owl.\n\n"
            "@nightowlpod @patridge\n"
            "#nightowl #ad #podcast"
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-preamble-1",
            title="Night Owl Podcast (YT only) | Viral Clips 2",
            caption_text=original_caption,
            hashtags=["#nightowl", "#ad", "#podcast"],
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: words if c.id == rec.id else None)

        def good_writer(_w: str, _k: list[str]) -> tuple[str, str]:
            return (
                "Walking away from $16,000,000",
                "He walked away from $16,000,000 on the table that afternoon.",
            )

        cc.check_clip(conn, cfg, rec.id, writer=good_writer)
        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert updated.title == "Walking away from $16,000,000"
        assert _lead_line(updated.caption_text) == "He walked away from $16,000,000 on the table that afternoon."
        for preserved in (
            "Credit: Night Owl Podcast",
            "Full episode: https://example.com/ep-42",
            "Paid partnership with Night Owl.",
            "@nightowlpod",
            "@patridge",
            "#nightowl",
            "#ad",
            "#podcast",
        ):
            assert preserved in updated.caption_text
        assert "#nightowl" in updated.hashtags
        assert "#ad" in updated.hashtags


def test_cq6_check_clip_never_holds_excludes_or_fails_and_error_gives_cq4_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        words = "A skunk wandered into the backyard. Everyone watched it steal the picnic basket."
        camp = make_campaign(
            id="cr-cq6",
            title="Backyard Wildlife (YT only)",
            platforms=["youtube"],
            ends_at=FAR_FUTURE,
        )
        cases = [
            ("clip-cq6-good", words, lambda _w, _k: ("Backyard skunk surprise", "A skunk wandered into the backyard.")),
            ("clip-cq6-wrong2", words, lambda _w, _k: ("Chef Marcus spent $99", "Chef Marcus spent $99.")),
            ("clip-cq6-none", words, lambda _w, _k: None),
            ("clip-cq6-raise", words, lambda _w, _k: (_ for _ in ()).throw(RuntimeError("model crashed"))),
            ("clip-cq6-silent", "", lambda _w, _k: (_ for _ in ()).throw(ValueError("bad output"))),
        ]
        words_map = {cid: w for cid, w, _ in cases}
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: words_map.get(c.id))

        for cid, w, writer in cases:
            _seed_clip(
                conn,
                cfg,
                camp,
                clip_id=cid,
                title="Backyard Wildlife (YT only)",
                caption_text="Old bad caption (YT only)\n\n#acme",
                status="ready",
            )
            cc.check_clip(conn, cfg, cid, writer=writer)
            assert _clip_row_status(conn, cid) == "ready"
            assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{cid}") is None
            assert db.kv_get(conn, f"exclude_reason:{cid}") is None

            stored = db.get_clip(conn, cid)
            assert stored is not None
            if cid == "clip-cq6-raise":
                assert _is_contiguous_subsequence(_word_tokens(stored.title), _word_tokens(words))
                assert _is_contiguous_subsequence(_word_tokens(_lead_line(stored.caption_text)), _word_tokens(words))
                assert cc.ok(stored.title, words, []) is True
                assert cc.ok(_lead_line(stored.caption_text), words, []) is True


def test_cq6_check_stored_respects_limit_and_checks_each_clip_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(id="cr-stored", title="Founder Stories | Viral Clips 2", ends_at=FAR_FUTURE)
        words_map: dict[str, str] = {}
        for i in range(5):
            cid = f"clip-stored-{i}"
            words_map[cid] = f"He built the shop from scratch and kept going on day {i + 1}."
            _seed_clip(
                conn,
                cfg,
                camp,
                clip_id=cid,
                title="Founder Stories | Viral Clips 2",
                caption_text="Old line | Viral Clips 2\n\n#acme",
                status="ready",
            )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: words_map.get(c.id))

        calls: list[str] = []

        def spy_writer(w: str, _k: list[str]) -> tuple[str, str]:
            calls.append(w)
            return ("Built the shop from scratch", w)

        n1 = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)
        n2 = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)
        n3 = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)
        calls_before_fourth = len(calls)
        n4 = cc.check_stored(conn, cfg, writer=spy_writer, limit=2)

        assert n1 == 2
        assert n2 == 2
        assert n3 == 1
        assert n4 == 0
        assert len(calls) == calls_before_fourth
        for i in range(5):
            cid = f"clip-stored-{i}"
            assert _clip_row_status(conn, cid) == "ready"
            assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{cid}") is None


def test_cq6_words_of_missing_file_returns_none_or_empty_without_holding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(id="cr-missing", title="Missing Audio Show", ends_at=FAR_FUTURE)
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-missing-file",
            title="Some title",
            caption_text="Some line\n\n#acme",
        )
        Path(rec.path).unlink(missing_ok=True)
        res = cc.words_of(conn, cfg, rec)
        assert res is None or isinstance(res, str)
        assert _clip_row_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None


def test_cq7_repair_lifts_hold_new_clips_only_dry_run_vs_apply_and_once_per_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        words = "A skunk wandered into the yard and carried away the picnic basket."
        camp = make_campaign(
            id="cr-repair-1",
            title="I Cooked For a Monkey (YT only)",
            required_tags=["#wildlife", "#ad"],
            required_mentions=["@wildshow"],
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions before posting")
        old_caption = (
            "Chef Marcus cooked for a monkey (YT only)\n\n"
            "Credit: Wild Show\n\n"
            "@wildshow\n"
            "#wildlife #ad"
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-holdnew-1",
            title="I Cooked For a Monkey (YT only)",
            caption_text=old_caption,
            hashtags=["#wildlife", "#ad"],
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        assert _clip_row_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is not None

        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: words if c.id == rec.id else None)

        writer_calls = 0

        def good_writer(_w: str, _k: list[str]) -> tuple[str, str]:
            nonlocal writer_calls
            writer_calls += 1
            return (
                "Skunk stole the picnic basket",
                "A skunk wandered into the yard and carried away the picnic basket.",
            )

        before_clip = db.get_clip(conn, rec.id)
        assert before_clip is not None
        camp_for_post = loop.with_rules(conn, camp, before_clip.best_platform)
        expected_old_caption, _old_tags, expected_old_title = loop.build_caption(
            before_clip, camp_for_post, before_clip.best_platform
        )
        assert expected_old_title != before_clip.title

        dry = cc.repair(conn, cfg, apply=False, writer=good_writer)
        assert len(dry) == 1
        entry = dry[0]
        assert set(entry.keys()) >= {"clip_id", "old_title", "new_title", "old_caption", "new_caption"}
        assert entry["clip_id"] == rec.id
        assert entry["old_title"] == expected_old_title
        assert entry["old_caption"] == expected_old_caption
        assert entry["new_title"] == "Skunk stole the picnic basket"
        assert _clip_row_status(conn, rec.id) == "excluded"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is not None
        assert db.get_clip(conn, rec.id).title == "I Cooked For a Monkey (YT only)"

        applied = cc.repair(conn, cfg, apply=True, writer=good_writer)
        assert len(applied) == 1
        assert applied[0]["clip_id"] == rec.id
        assert _clip_row_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None

        repaired = db.get_clip(conn, rec.id)
        assert repaired is not None
        assert repaired.title == "Skunk stole the picnic basket"
        assert _lead_line(repaired.caption_text) == "A skunk wandered into the yard and carried away the picnic basket."
        for kept in ("Credit: Wild Show", "@wildshow", "#wildlife", "#ad"):
            assert kept in repaired.caption_text

        expected_new_caption, _new_tags, expected_new_title = loop.build_caption(
            repaired, camp_for_post, repaired.best_platform
        )
        assert applied[0]["old_title"] == expected_old_title
        assert applied[0]["old_caption"] == expected_old_caption
        assert applied[0]["new_title"] == expected_new_title
        assert applied[0]["new_caption"] == expected_new_caption
        assert entry["new_title"] == expected_new_title
        assert entry["new_caption"] == expected_new_caption

        calls_after_first = writer_calls
        second = cc.repair(conn, cfg, apply=True, writer=good_writer)
        assert second == []
        assert writer_calls == calls_after_first

        # Re-holding the exact same clip with the exact same text must not repair it a second time.
        conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (rec.id,))
        db.kv_set(
            conn,
            f"{db.CLIP_HOLD_PREFIX}{rec.id}",
            json.dumps({"reason": "re-held", "ts": fmt_iso(NOW), "by": "hold-new"}),
        )
        conn.commit()
        third = cc.repair(conn, cfg, apply=True, writer=good_writer)
        assert third == []
        assert writer_calls == calls_after_first


def _snapshot_account_events(conn: sqlite3.Connection, account_id: str) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT account_id, ts, kind, detail FROM account_events WHERE account_id=? ORDER BY rowid",
        (account_id,),
    ).fetchall()
    return [tuple(r) for r in rows]


def test_cq7_repair_leaves_every_other_hold_exclusion_and_stop_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        words = "He walked away from sixteen million dollars on the table."
        # 1. Eligible hold-new clip on a live joined campaign (positive control for posting).
        live_camp = make_campaign(
            id="cr-live",
            title="Pat Ridge | Viral Clips 2",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        eligible = _seed_clip(
            conn,
            cfg,
            live_camp,
            clip_id="clip-eligible",
            title="Pat Ridge | Viral Clips 2",
            caption_text="Bad text | Viral Clips 2\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")

        # Group A (must stay completely untouched by repair):
        # 2. Manual hold (by owner, not hold-new).
        manual = _seed_clip(
            conn,
            cfg,
            live_camp,
            clip_id="clip-manual-hold",
            title="Manual Held Title",
            caption_text="Manual held line\n\n#acme",
            status="excluded",
        )
        manual_hold_val = json.dumps({"reason": "owner check", "ts": fmt_iso(NOW), "by": "owner"})
        db.kv_set(conn, f"{db.CLIP_HOLD_PREFIX}{manual.id}", manual_hold_val)

        # 3. Plain quality exclusion (no hold-new).
        excluded = _seed_clip(
            conn,
            cfg,
            live_camp,
            clip_id="clip-quality-excl",
            title="Excluded Title",
            caption_text="Excluded line\n\n#acme",
            status="excluded",
            exclude_reason="subtitle qc failed",
        )

        # 4. Combined hold-new + exclude_reason (not held ONLY by hold_new_clips).
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        both_held = _seed_clip(
            conn,
            cfg,
            live_camp,
            clip_id="clip-both-excl",
            title="Both Held Title",
            caption_text="Both held line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        db.kv_set(conn, f"exclude_reason:{both_held.id}", "duplicate clip")

        # 5. Ended campaign (stored status='done').
        done_camp = make_campaign(
            id="cr-done",
            title="Stopped Show | Viral Clips 2",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        done_clip = _seed_clip(
            conn,
            cfg,
            done_camp,
            clip_id="clip-camp-done",
            title="Stopped Show | Viral Clips 2",
            caption_text="Stopped show line\n\n#acme",
            status="ready",
            campaign_status="done",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        done_hold_before = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{done_clip.id}")

        # 6. never_join:<id> campaign.
        nj_camp = make_campaign(
            id="cr-neverjoin",
            title="Never Join Show",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        nj_clip = _seed_clip(
            conn,
            cfg,
            nj_camp,
            clip_id="clip-neverjoin",
            title="Never Join Show",
            caption_text="Never join line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        db.kv_set(conn, f"never_join:{nj_camp.id}", "owner skipped")
        nj_hold_before = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{nj_clip.id}")

        # 7. Review row (clip_reviews state='waiting').
        rev_camp = make_campaign(
            id="cr-review",
            title="Review Show",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        rev_clip = _seed_clip(
            conn,
            cfg,
            rev_camp,
            clip_id="clip-review",
            title="Review Show",
            caption_text="Review line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        conn.execute(
            "INSERT INTO clip_reviews(clip_id, account_id, expires_at, state, note) VALUES(?,?,?,?,?)",
            (rev_clip.id, "yt1", fmt_iso(NOW + timedelta(hours=24)), "waiting", "pending owner review"),
        )
        conn.commit()
        rev_hold_before = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rev_clip.id}")

        # Group B (campaign or account stops: repair may lift the clip hold, but the stop
        # record itself must stay byte-for-byte unchanged and autoclip.loop must not post them):
        # 8. Paused campaign (live paused:<cid>).
        paused_camp = make_campaign(
            id="cr-paused",
            title="Paused Show | Viral Clips 2",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        paused_clip = _seed_clip(
            conn,
            cfg,
            paused_camp,
            clip_id="clip-camp-paused",
            title="Paused Show | Viral Clips 2",
            caption_text="Paused show line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        db.set_paused_flag(conn, paused_camp.id, "paused by owner", now=NOW)
        paused_kv_before = db.kv_get(conn, f"paused:{paused_camp.id}")
        assert paused_kv_before is not None

        # 9. Missing sound step (requires_sound:<cid>).
        music_camp = make_campaign(
            id="cr-music",
            title="Music Rights Show",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        music_clip = _seed_clip(
            conn,
            cfg,
            music_camp,
            clip_id="clip-music",
            title="Music Rights Show",
            caption_text="Music line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        db.flag_requires_sound(conn, cfg, music_camp.id, music_camp.title)
        sound_kv_before = db.kv_get(conn, f"requires_sound:{music_camp.id}")
        assert sound_kv_before is not None

        # 10. Account stop (action_block on sole instagram account ig1).
        acct_camp = make_campaign(
            id="cr-acctstop",
            title="Account Stop Show",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 3.0},
            ends_at=FAR_FUTURE,
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        acct_clip = _seed_clip(
            conn,
            cfg,
            acct_camp,
            clip_id="clip-acct-stop",
            title="Account Stop Show",
            caption_text="Account stop line\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")
        db.record_event(conn, "ig1", "action_block", "instagram action block", ts=NOW)
        ig1_events_before = _snapshot_account_events(conn, "ig1")
        assert ig1_events_before

        distinct_words = {
            eligible.id: "He walked away from sixteen million dollars on the studio table.",
            paused_clip.id: "She built a bakery in Portland after leaving the software team.",
            music_clip.id: "The drummer missed the final cue during the acoustic rehearsal.",
            acct_clip.id: "Two brothers restored an antique truck inside their garage.",
        }
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: distinct_words.get(c.id, words))

        def distinct_writer(w: str, _k: list[str]) -> tuple[str, str]:
            first = w.rstrip(".")
            return (first[:60], w)

        repaired = cc.repair(
            conn,
            cfg,
            apply=True,
            writer=distinct_writer,
        )
        repaired_ids = {r["clip_id"] for r in repaired}
        assert eligible.id in repaired_ids
        assert _clip_row_status(conn, eligible.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{eligible.id}") is None

        # Group A must be completely untouched.
        untouched = [manual, excluded, both_held, done_clip, nj_clip, rev_clip]
        for p in untouched:
            assert p.id not in repaired_ids, f"untouched clip {p.id} must not be repaired"
            assert _clip_row_status(conn, p.id) == "excluded"
            stored = db.get_clip(conn, p.id)
            assert stored is not None
            assert stored.title == p.title
            assert stored.caption_text == p.caption_text

        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{manual.id}") == manual_hold_val
        assert db.kv_get(conn, f"exclude_reason:{excluded.id}") == "subtitle qc failed"
        assert db.kv_get(conn, f"exclude_reason:{both_held.id}") == "duplicate clip"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{done_clip.id}") == done_hold_before
        assert conn.execute("SELECT status FROM campaigns WHERE id=?", (done_camp.id,)).fetchone()["status"] == "done"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{nj_clip.id}") == nj_hold_before
        assert db.kv_get(conn, f"never_join:{nj_camp.id}") == "owner skipped"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rev_clip.id}") == rev_hold_before
        assert conn.execute("SELECT state FROM clip_reviews WHERE clip_id=?", (rev_clip.id,)).fetchone()["state"] == "waiting"

        # Group B stop records must be unchanged byte for byte.
        assert db.kv_get(conn, f"paused:{paused_camp.id}") == paused_kv_before
        assert db.kv_get(conn, f"requires_sound:{music_camp.id}") == sound_kv_before
        assert _snapshot_account_events(conn, "ig1") == ig1_events_before

        # Real posting pass via autoclip.loop.post_stage:
        # First pass proves the repaired unstopped clip (eligible) really posts.
        spy = install_post_spy(monkeypatch)
        post_t1 = NOW + timedelta(hours=10)
        res1 = loop.post_stage(conn, cfg, now=post_t1)
        assert spy.uploads_of(eligible.path), f"control eligible clip should post, got {res1}"

        # Subsequent passes with only Group B stopped clips remaining must never post any of them.
        post_t2 = post_t1 + timedelta(hours=1)
        loop.post_stage(conn, cfg, now=post_t2)
        loop.post_stage(conn, cfg, now=post_t2, account_id="yt1")
        loop.post_stage(conn, cfg, now=post_t2, account_id="ig1")
        for stopped_clip in (paused_clip, music_clip, acct_clip):
            assert spy.uploads_of(stopped_clip.path) == [], f"stopped clip {stopped_clip.id} must not be posted"
            cnt = conn.execute("SELECT COUNT(*) FROM posts WHERE clip_id=?", (stopped_clip.id,)).fetchone()[0]
            assert cnt == 0, f"stopped clip {stopped_clip.id} must have no posts row"

def test_cq7_cli_fix_captions_dry_run_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cc = _cc()
    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    words = "A skunk wandered into the backyard and stole the picnic basket."
    with closing(conn):
        camp = make_campaign(id="cr-cli", title="I Cooked For a Monkey (YT only)", ends_at=FAR_FUTURE)
        db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cli-1",
            title="I Cooked For a Monkey (YT only)",
            caption_text="Chef Marcus cooked for a monkey (YT only)\n\n#acme",
            status="ready",
        )
        db.kv_set(conn, db.HOLD_NEW_KEY, "")

        manual = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cli-manual",
            title="Keep Manual Hold",
            caption_text="Keep manual line\n\n#acme",
            status="excluded",
        )
        db.kv_set(
            conn,
            f"{db.CLIP_HOLD_PREFIX}{manual.id}",
            json.dumps({"reason": "manual", "ts": fmt_iso(NOW), "by": "owner"}),
        )

    monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: words)

    rc_dry, _out_dry, _err_dry = _run_cli(["fix-captions"])
    assert rc_dry == 0
    with closing(db.connect(cfg)) as conn2:
        assert _clip_row_status(conn2, rec.id) == "excluded"
        assert db.kv_get(conn2, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is not None

    rc_apply, _out_apply, _err_apply = _run_cli(["fix-captions", "--apply"])
    assert rc_apply == 0
    with closing(db.connect(cfg)) as conn3:
        assert _clip_row_status(conn3, rec.id) == "ready"
        assert db.kv_get(conn3, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        updated = db.get_clip(conn3, rec.id)
        assert updated is not None
        assert "(YT only)" not in updated.title
        assert "(YT only)" not in updated.caption_text
        assert "#acme" in updated.caption_text
        assert cc.ok(updated.title, words, []) is True
        assert cc.ok(_lead_line(updated.caption_text), words, []) is True
        assert _clip_row_status(conn3, manual.id) == "excluded"
        assert db.kv_get(conn3, f"{db.CLIP_HOLD_PREFIX}{manual.id}") is not None


def test_cq8_check_clip_and_settle_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cc = _cc()
    words = "He walked away from sixteen million dollars on the table that afternoon."
    titles = ["Pat Ridge | Viral Clips 2"]

    t1, c1 = cc.settle(
        words,
        ["Pat Ridge"],
        titles,
        lambda _w, _k: ("Pat Ridge on $16,000,000", "Pat Ridge walked away from $16,000,000 on the table."),
    )
    t2, c2 = cc.settle(words, ["Pat Ridge"], titles, lambda _w, _k: (t1, c1))
    assert (t2, c2) == (t1, c1)

    ft1, fc1 = cc.settle(words, ["Pat Ridge"], titles, lambda _w, _k: None)
    ft2, fc2 = cc.settle(words, ["Pat Ridge"], titles, lambda _w, _k: (ft1, fc1))
    assert (ft2, fc2) == (ft1, fc1)

    _, cfg, conn = _make_world(tmp_path, monkeypatch)
    with closing(conn):
        camp = make_campaign(
            id="cr-cq8",
            title="Pat Ridge | Viral Clips 2",
            required_tags=["#patridge", "#ad"],
            required_mentions=["@patridge"],
            ends_at=FAR_FUTURE,
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id="clip-cq8-1",
            title="Pat Ridge | Viral Clips 2",
            caption_text="Wrong text $60 million\n\nCredit: Pat Ridge\n\n@patridge\n#patridge #ad",
            hashtags=["#patridge", "#ad"],
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: words)

        cc.check_clip(conn, cfg, rec.id, writer=lambda _w, _k: None)
        after_first = db.get_clip(conn, rec.id)
        status_first = _clip_row_status(conn, rec.id)
        assert after_first is not None

        cc.check_clip(
            conn,
            cfg,
            rec.id,
            writer=lambda _w, _k: (after_first.title, _lead_line(after_first.caption_text)),
        )
        after_second = db.get_clip(conn, rec.id)
        assert after_second is not None
        assert after_second.title == after_first.title
        assert after_second.caption_text == after_first.caption_text
        assert after_second.hashtags == after_first.hashtags
        assert _clip_row_status(conn, rec.id) == status_first


# ===========================================================================
# Hypothesis property tests: one per rule named with its rule id (CQ1..CQ8)
# ===========================================================================

_NON_ENGLISH_NAMES = [
    ("Valkor", "Válkor"),
    ("Mirella", "Mírella"),
    ("Korsak", "Korsák"),
    ("Trelvin", "Trélvin"),
    ("Zoriana", "Zoriána"),
    ("Alvarez", "Álvarez"),
    ("Beyonce", "Beyoncé"),
    ("Francois", "François"),
]

_COMMON_CAPS = ["WAIT", "NEVER", "WATCH", "UNTIL", "THE", "END", "THIS", "MOMENT", "NOBODY"]
_COMMON_SENT_STARTS = ["Nobody", "Honestly", "Always", "Never", "Listen", "Watch"]

_NUMBER_PAIRS = [
    (16000000, "sixteen million", "$16,000,000", "$60 million"),
    (250000, "two hundred fifty thousand", "250,000", "520,000"),
    (3500, "three thousand five hundred", "$3,500", "$9,500"),
    (42, "forty two", "42", "84"),
    (18, "eighteen", "18", "80"),
    (7, "seven", "7", "17"),
]

_BRACKET_LABELS = ["(YT only)", "[UGC]", "(US only)", "(UK)", "(TikTok)", "[Shorts]", "(IG Reels)"]
_PIPE_LABELS = ["| Viral Clips 2", "| Season 4 Clips", "| Paid Bounty", "| Official Cuts"]
_MONEY_LABELS = ["$3 CPM", "$4.50 CPM", "$10,000 budget", "$25,000 budget"]

_SPOKEN_WORDS_POOL = [
    "skunk",
    "backyard",
    "picnic",
    "basket",
    "studio",
    "founder",
    "microphone",
    "kitchen",
    "morning",
    "quiet",
    "floor",
    "camera",
    "crowd",
    "table",
    "coffee",
    "window",
    "garden",
    "bridge",
    "winter",
    "story",
]

_EX_COUNTER = itertools.count(1)


@seed(SEED)
@settings(max_examples=25, **PROP_SETTINGS)
@given(
    words_list=st.lists(st.sampled_from(_SPOKEN_WORDS_POOL), min_size=6, max_size=16),
    brief_tag=st.integers(min_value=1000, max_value=9999),
    score_tag=st.integers(min_value=1000, max_value=9999),
    bracket=st.sampled_from(_BRACKET_LABELS),
    pipe=st.sampled_from(_PIPE_LABELS),
)
def test_cq1_property_writer_gets_only_final_cut_words_and_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words_list: list[str],
    brief_tag: int,
    score_tag: int,
    bracket: str,
    pipe: str,
) -> None:
    cc = _cc()
    ex_dir = tmp_path / f"cq1_{next(_EX_COUNTER)}"
    _, cfg, conn = _make_world(ex_dir, monkeypatch)
    brief_secret = f"BRIEFSECRET{brief_tag}"
    score_secret = f"SCORESECRET{score_tag}"
    final_words = "The " + " ".join(words_list) + "."
    with closing(conn):
        camp = make_campaign(
            id=f"cr-cq1-{brief_tag}",
            title=f"Pat Ridge {bracket} {pipe}",
            brief_text=f"{brief_secret} talk about Chef Zorblax for $9 CPM.",
            ends_at=FAR_FUTURE,
        )
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id=f"clip-cq1-{score_tag}",
            title=camp.title,
            caption_text=f"{score_secret} {camp.title}\n\n#acme",
            evidence={"summary": f"{score_secret} Chef Zorblax"},
            score_summary=f"{score_secret} Chef Zorblax",
            job_id=f"job-cq1-{score_tag}",
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: final_words)

        seen: list[tuple[str, list[str]]] = []

        def spy_writer(w: str, names: list[str]) -> tuple[str, str]:
            seen.append((w, list(names)))
            return (f"The {words_list[0]} {words_list[1]} moment", final_words)

        cc.check_clip(conn, cfg, rec.id, writer=spy_writer)
        assert seen
        for got_w, got_names in seen:
            assert _word_tokens(got_w) == _word_tokens(final_words)
            combined = got_w + " " + " ".join(got_names)
            assert brief_secret not in combined
            assert score_secret not in combined
            assert "Zorblax" not in combined

        updated = db.get_clip(conn, rec.id)
        assert updated is not None
        assert brief_secret not in updated.title and brief_secret not in updated.caption_text
        assert score_secret not in updated.title and score_secret not in updated.caption_text


@seed(SEED)
@settings(max_examples=35, **PROP_SETTINGS)
@given(
    base_title=st.sampled_from(["I Cooked For a Monkey", "Night Owl Show", "Pat Ridge", "Fast Lane Gaming"]),
    bracket=st.sampled_from(_BRACKET_LABELS),
    pipe=st.sampled_from(_PIPE_LABELS),
    money=st.sampled_from(_MONEY_LABELS),
    words_list=st.lists(st.sampled_from(_SPOKEN_WORDS_POOL), min_size=6, max_size=14),
    echo_mode=st.sampled_from(["raw_title", "stripped_title", "labels_in_body"]),
)
def test_cq2_property_campaign_labels_never_leak_and_never_bare_title(
    base_title: str,
    bracket: str,
    pipe: str,
    money: str,
    words_list: list[str],
    echo_mode: str,
) -> None:
    cc = _cc()
    camp_title = f"{base_title} {bracket} {pipe}"
    spoken = "The " + " ".join(words_list) + "."
    pipe_tail = pipe.split("|", 1)[1].strip()

    def adversarial_writer(_w: str, _k: list[str]) -> tuple[str, str]:
        if echo_mode == "raw_title":
            return (camp_title, f"{camp_title} {money}")
        if echo_mode == "stripped_title":
            return (base_title, f"The {words_list[0]} {bracket} {money}")
        return (f"The {words_list[0]} {bracket} {pipe}", f"The {words_list[1]} {money} {pipe}")

    title, caption = cc.settle(spoken, [base_title], [camp_title], adversarial_writer)
    assert _fold(title).strip() != _fold(camp_title).strip()
    assert _fold(title).strip() != _fold(base_title).strip()
    for text in (title, caption):
        assert bracket not in text
        assert pipe_tail not in text
        assert "|" not in text
        assert "CPM" not in text.upper()
        assert "budget" not in text.lower()


@seed(SEED)
@settings(max_examples=40, **PROP_SETTINGS)
@given(
    num_pair=st.sampled_from(_NUMBER_PAIRS),
    name_indices=st.lists(st.integers(min_value=0, max_value=len(_NON_ENGLISH_NAMES) - 1), min_size=2, max_size=2, unique=True),
    use_accent_in_text=st.booleans(),
    put_name_in_k=st.booleans(),
    sent_start=st.sampled_from(_COMMON_SENT_STARTS),
    caps_word=st.sampled_from(_COMMON_CAPS),
    k_num=st.sampled_from([1, 2, 3, 5]),
)
def test_cq3_property_numbers_and_names_iff(
    num_pair: tuple[int, str, str, str],
    name_indices: list[int],
    use_accent_in_text: bool,
    put_name_in_k: bool,
    sent_start: str,
    caps_word: str,
    k_num: int,
) -> None:
    cc = _cc()
    _val, num_words, num_good, num_bad = num_pair
    plain_in, acc_in = _NON_ENGLISH_NAMES[name_indices[0]]
    plain_out, acc_out = _NON_ENGLISH_NAMES[name_indices[1]]

    source_name = plain_in if use_accent_in_text else acc_in
    text_name = acc_in if use_accent_in_text else plain_in
    foreign_name = acc_out if use_accent_in_text else plain_out

    if put_name_in_k:
        words = f"they talked about {num_words} dollars on the table today."
        names = [source_name, f"Formula {k_num}"]
    else:
        words = f"{source_name.lower()} talked about {num_words} dollars on the table today."
        names = [f"Formula {k_num}"]

    good_text = f"{sent_start} saw {text_name} win {num_good} at Formula {k_num} {caps_word}!"
    assert cc.ok(good_text, words, names) is True

    bad_num_text = f"{sent_start} saw {text_name} win {num_bad} today."
    assert cc.ok(bad_num_text, words, names) is False

    bad_name_text = f"{sent_start} saw {foreign_name} talk about {num_good} today."
    assert cc.ok(bad_name_text, words, names) is False

    bad_caps_name = f"{plain_out.upper()} SAW {num_good} TODAY"
    assert cc.ok(bad_caps_name, words, names) is False

    bad_start_name = f"{foreign_name} talked about {num_good} today."
    assert cc.ok(bad_start_name, words, names) is False


@seed(SEED)
@settings(max_examples=40, **PROP_SETTINGS)
@given(
    words_list=st.lists(st.sampled_from(_SPOKEN_WORDS_POOL), min_size=10, max_size=45),
    punctuated=st.booleans(),
    title_limit=st.integers(min_value=30, max_value=80),
    caption_limit=st.integers(min_value=60, max_value=180),
    writer_mode=st.sampled_from(["good", "retry_good", "wrong_twice", "none", "raises", "nonsense"]),
)
def test_cq4_property_result_is_ok_or_ordered_quote(
    words_list: list[str],
    punctuated: bool,
    title_limit: int,
    caption_limit: int,
    writer_mode: str,
) -> None:
    cc = _cc()
    if punctuated:
        mid = len(words_list) // 2
        spoken = " ".join(words_list[:mid]) + ". " + " ".join(words_list[mid:]) + "."
    else:
        spoken = " ".join(words_list)
    w_tokens = _word_tokens(spoken)

    q_title = cc.quote(spoken, title_limit)
    q_cap = cc.quote(spoken, caption_limit)
    for q, lim in ((q_title, title_limit), (q_cap, caption_limit)):
        assert 0 < len(q) <= lim
        assert _is_contiguous_subsequence(_word_tokens(q), w_tokens)
        assert cc.ok(q, spoken, []) is True

    calls = 0

    def writer(_w: str, _k: list[str]):
        nonlocal calls
        calls += 1
        if writer_mode == "good":
            return (f"The {words_list[0]} {words_list[1]}", f"Watch the {words_list[0]} {words_list[1]} moment")
        if writer_mode == "retry_good":
            if calls == 1:
                return ("Zorblax spent $999,999", "Zorblax spent $999,999")
            return (f"The {words_list[0]} {words_list[1]}", f"Watch the {words_list[0]} {words_list[1]} moment")
        if writer_mode == "wrong_twice":
            return ("Zorblax spent $999,999", "Zorblax spent $999,999")
        if writer_mode == "none":
            return None
        if writer_mode == "raises":
            raise RuntimeError("transient writer error")
        return ("   ", "")

    title, caption = cc.settle(
        spoken,
        [],
        ["Show Name (YT only)"],
        writer,
        title_limit=title_limit,
        caption_limit=caption_limit,
    )
    assert calls <= 2
    assert 0 < len(title) <= title_limit
    assert 0 < len(caption) <= caption_limit
    assert cc.ok(title, spoken, []) is True
    assert cc.ok(caption, spoken, []) is True
    if writer_mode in ("wrong_twice", "none", "raises", "nonsense"):
        assert _is_contiguous_subsequence(_word_tokens(title), w_tokens)
        assert _is_contiguous_subsequence(_word_tokens(caption), w_tokens)


@seed(SEED)
@settings(max_examples=30, **PROP_SETTINGS)
@given(
    whitespace=st.sampled_from(["", " ", "   \n\t  "]),
    k_names=st.one_of(
        st.just([]),
        st.lists(st.sampled_from(["Rocket League", "Pat Ridge", "Elden Ring", "Formula 1", "Beyoncé"]), min_size=1, max_size=2, unique=True),
    ),
    default_line=st.sampled_from(["Clip", "Gameplay clip", "Watch this"]),
    writer_mode=st.sampled_from(["hallucinate", "none", "raises"]),
)
def test_cq5_property_silent_clip_only_k_or_default(
    whitespace: str,
    k_names: list[str],
    default_line: str,
    writer_mode: str,
) -> None:
    cc = _cc()

    def writer(_w: str, _k: list[str]):
        if writer_mode == "hallucinate":
            return ("Zorblax hit 999 in Fortnite", "Zorblax clutched 999 times (YT only)")
        if writer_mode == "none":
            return None
        raise RuntimeError("writer offline")

    title, caption = cc.settle(
        whitespace,
        k_names,
        ["Campaign Name (YT only) | Viral Clips 2"],
        writer,
        default_line=default_line,
    )
    if not k_names:
        assert title == default_line
        assert caption == default_line
    else:
        assert title and caption
        assert cc.ok(title, "", k_names) is True
        assert cc.ok(caption, "", k_names) is True
        for text in (title, caption):
            assert "Zorblax" not in text
            assert "Fortnite" not in text
            assert "999" not in text
            assert "(YT only)" not in text
            assert "Viral Clips 2" not in text


@seed(SEED)
@settings(max_examples=25, **PROP_SETTINGS)
@given(
    has_speech=st.booleans(),
    words_list=st.lists(st.sampled_from(_SPOKEN_WORDS_POOL), min_size=6, max_size=18),
    writer_mode=st.sampled_from(["good", "retry_good", "wrong_twice", "none", "raises", "nonsense"]),
)
def test_cq6_property_no_outcome_is_ever_a_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_speech: bool,
    words_list: list[str],
    writer_mode: str,
) -> None:
    cc = _cc()
    ex_id = next(_EX_COUNTER)
    _, cfg, conn = _make_world(tmp_path / f"cq6_{ex_id}", monkeypatch)
    spoken = " ".join(words_list) + "." if has_speech else ""
    with closing(conn):
        camp = make_campaign(id=f"cr-cq6-{ex_id}", title="Show (YT only) | Viral Clips 2", ends_at=FAR_FUTURE)
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id=f"clip-cq6-{ex_id}",
            title=camp.title,
            caption_text=f"Old line (YT only)\n\n#acme",
            status="ready",
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: spoken)

        calls = 0

        def writer(_w: str, _k: list[str]):
            nonlocal calls
            calls += 1
            if writer_mode == "good":
                return ("Quiet studio story", "A quiet studio story from the morning.")
            if writer_mode == "retry_good":
                if calls == 1:
                    return ("Zorblax spent $999", "Zorblax spent $999")
                return ("Quiet studio story", "A quiet studio story from the morning.")
            if writer_mode == "wrong_twice":
                return ("Zorblax spent $999", "Zorblax spent $999")
            if writer_mode == "none":
                return None
            if writer_mode == "raises":
                raise RuntimeError("boom inside check")
            return ("", "   ")

        cc.check_clip(conn, cfg, rec.id, writer=writer)
        assert _clip_row_status(conn, rec.id) == "ready"
        assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") is None
        assert db.kv_get(conn, f"exclude_reason:{rec.id}") is None
        stored = db.get_clip(conn, rec.id)
        assert stored is not None
        assert "#acme" in stored.caption_text


@seed(SEED)
@settings(max_examples=20, **PROP_SETTINGS)
@given(
    n_eligible=st.integers(min_value=1, max_value=2),
    untouched_kinds=st.lists(
        st.sampled_from(["manual", "excluded", "done", "never_join", "review"]),
        min_size=1,
        max_size=3,
        unique=True,
    ),
    stop_kinds=st.lists(
        st.sampled_from(["paused", "music", "acct_stop"]),
        min_size=1,
        max_size=3,
        unique=True,
    ),
)
def test_cq7_property_other_holds_and_stops_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n_eligible: int,
    untouched_kinds: list[str],
    stop_kinds: list[str],
) -> None:
    cc = _cc()
    ex_id = next(_EX_COUNTER)
    _, cfg, conn = _make_world(tmp_path / f"cq7_{ex_id}", monkeypatch)
    spoken = "He walked away from sixteen million dollars on the table."
    with closing(conn):
        live_camp = make_campaign(
            id=f"cr-live-{ex_id}",
            title="Pat Ridge | Viral Clips 2",
            platforms=["youtube"],
            cpm_by_platform={"youtube": 3.0},
            ends_at=FAR_FUTURE,
        )
        eligible_ids: list[str] = []
        for i in range(n_eligible):
            db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
            r = _seed_clip(
                conn,
                cfg,
                live_camp,
                clip_id=f"el-{ex_id}-{i}",
                title="Pat Ridge | Viral Clips 2",
                caption_text="Bad text | Viral Clips 2\n\n#acme",
                status="ready",
            )
            db.kv_set(conn, db.HOLD_NEW_KEY, "")
            eligible_ids.append(r.id)

        untouched_records: list[tuple[str, ClipRecord, str, str | None]] = []
        for j, kind in enumerate(untouched_kinds):
            cid_camp = f"cr-unt-{ex_id}-{j}"
            camp = make_campaign(
                id=cid_camp,
                title=f"Untouched {kind} Show",
                platforms=["youtube"],
                cpm_by_platform={"youtube": 3.0},
                ends_at=FAR_FUTURE,
            )
            clip_id = f"unt-{ex_id}-{kind}"
            if kind == "manual":
                rec = _seed_clip(
                    conn, cfg, camp, clip_id=clip_id, title="Keep Manual", caption_text="Keep\n\n#acme", status="excluded"
                )
                db.kv_set(
                    conn,
                    f"{db.CLIP_HOLD_PREFIX}{clip_id}",
                    json.dumps({"reason": "owner", "ts": fmt_iso(NOW), "by": "owner"}),
                )
            elif kind == "excluded":
                rec = _seed_clip(
                    conn,
                    cfg,
                    camp,
                    clip_id=clip_id,
                    title="Keep Excl",
                    caption_text="Keep\n\n#acme",
                    status="excluded",
                    exclude_reason="qc failed",
                )
            else:
                db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
                rec = _seed_clip(
                    conn,
                    cfg,
                    camp,
                    clip_id=clip_id,
                    title=f"Keep {kind}",
                    caption_text="Keep\n\n#acme",
                    status="ready",
                    campaign_status="done" if kind == "done" else "joined",
                )
                db.kv_set(conn, db.HOLD_NEW_KEY, "")
                if kind == "never_join":
                    db.kv_set(conn, f"never_join:{cid_camp}", "skipped")
                elif kind == "review":
                    conn.execute(
                        "INSERT INTO clip_reviews(clip_id, account_id, expires_at, state, note) VALUES(?,?,?,?,?)",
                        (clip_id, "yt1", fmt_iso(NOW + timedelta(hours=24)), "waiting", ""),
                    )
                    conn.commit()
            hold_before = db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{clip_id}")
            untouched_records.append((kind, rec, cid_camp, hold_before))

        stop_records: list[tuple[str, ClipRecord, str, Any]] = []
        for k, kind in enumerate(stop_kinds):
            cid_camp = f"cr-stop-{ex_id}-{k}"
            plat = "instagram" if kind == "acct_stop" else "youtube"
            camp = make_campaign(
                id=cid_camp,
                title=f"Stopped {kind} Show",
                platforms=[plat],
                cpm_by_platform={plat: 3.0},
                ends_at=FAR_FUTURE,
            )
            clip_id = f"stop-{ex_id}-{kind}"
            db.kv_set(conn, db.HOLD_NEW_KEY, "check captions")
            rec = _seed_clip(
                conn,
                cfg,
                camp,
                clip_id=clip_id,
                title=f"Stop {kind} | Viral Clips 2",
                caption_text=f"Bad {kind} | Viral Clips 2\n\n#acme",
                status="ready",
            )
            db.kv_set(conn, db.HOLD_NEW_KEY, "")
            if kind == "paused":
                db.set_paused_flag(conn, cid_camp, "paused by owner", now=NOW)
                snap: Any = db.kv_get(conn, f"paused:{cid_camp}")
            elif kind == "music":
                db.flag_requires_sound(conn, cfg, cid_camp, camp.title)
                snap = db.kv_get(conn, f"requires_sound:{cid_camp}")
            else:
                db.record_event(conn, "ig1", "action_block", "blocked", ts=NOW)
                snap = _snapshot_account_events(conn, "ig1")
            stop_records.append((kind, rec, cid_camp, snap))

        stop_words_map = {
            "paused": "She built a bakery in Portland after leaving the software team.",
            "music": "The drummer missed the final cue during the acoustic rehearsal.",
            "acct_stop": "Two brothers restored an antique truck inside their garage.",
        }
        per_clip_words = {rec.id: stop_words_map[kind] for kind, rec, _c, _s in stop_records}
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, c: per_clip_words.get(c.id, spoken))
        writer = lambda w, _k: (w.rstrip(".")[:60], w)

        untouched_ids = {rec.id for _k, rec, _c, _h in untouched_records}

        dry = cc.repair(conn, cfg, apply=False, writer=writer)
        dry_ids = {d["clip_id"] for d in dry}
        assert set(eligible_ids) <= dry_ids
        assert dry_ids.isdisjoint(untouched_ids)
        for eid in eligible_ids:
            assert _clip_row_status(conn, eid) == "excluded"

        applied = cc.repair(conn, cfg, apply=True, writer=writer)
        applied_ids = {d["clip_id"] for d in applied}
        assert set(eligible_ids) <= applied_ids
        assert applied_ids.isdisjoint(untouched_ids)
        for eid in eligible_ids:
            assert _clip_row_status(conn, eid) == "ready"
            assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{eid}") is None

        for kind, rec, cid_camp, hold_before in untouched_records:
            assert _clip_row_status(conn, rec.id) == "excluded"
            assert db.kv_get(conn, f"{db.CLIP_HOLD_PREFIX}{rec.id}") == hold_before
            stored = db.get_clip(conn, rec.id)
            assert stored is not None
            assert stored.title == rec.title
            assert stored.caption_text == rec.caption_text
            if kind == "done":
                assert conn.execute("SELECT status FROM campaigns WHERE id=?", (cid_camp,)).fetchone()["status"] == "done"
            elif kind == "never_join":
                assert db.kv_get(conn, f"never_join:{cid_camp}") == "skipped"
            elif kind == "review":
                assert conn.execute("SELECT state FROM clip_reviews WHERE clip_id=?", (rec.id,)).fetchone()["state"] == "waiting"

        for kind, rec, cid_camp, snap_before in stop_records:
            if kind == "paused":
                assert db.kv_get(conn, f"paused:{cid_camp}") == snap_before
            elif kind == "music":
                assert db.kv_get(conn, f"requires_sound:{cid_camp}") == snap_before
            else:
                assert _snapshot_account_events(conn, "ig1") == snap_before

        # Mark eligible clips already posted so the real posting pass reaches every stopped clip.
        for eid in eligible_ids:
            conn.execute("UPDATE clips SET status='posted' WHERE id=?", (eid,))
        conn.commit()
        spy = install_post_spy(monkeypatch)
        post_t = NOW + timedelta(hours=10)
        loop.post_stage(conn, cfg, now=post_t)
        loop.post_stage(conn, cfg, now=post_t, account_id="yt1")
        loop.post_stage(conn, cfg, now=post_t, account_id="ig1")
        for _kind, rec, _cid_camp, _snap in stop_records:
            assert spy.uploads_of(rec.path) == []
            cnt = conn.execute("SELECT COUNT(*) FROM posts WHERE clip_id=?", (rec.id,)).fetchone()[0]
            assert cnt == 0

        assert cc.repair(conn, cfg, apply=True, writer=writer) == []

@seed(SEED)
@settings(max_examples=25, **PROP_SETTINGS)
@given(
    words_list=st.lists(st.sampled_from(_SPOKEN_WORDS_POOL), min_size=8, max_size=24),
    bracket=st.sampled_from(_BRACKET_LABELS),
    pipe=st.sampled_from(_PIPE_LABELS),
    title_limit=st.integers(min_value=35, max_value=69),
    caption_limit=st.integers(min_value=70, max_value=150),
    writer_mode=st.sampled_from(["good", "none", "wrong_twice"]),
)
def test_cq8_property_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words_list: list[str],
    bracket: str,
    pipe: str,
    title_limit: int,
    caption_limit: int,
    writer_mode: str,
) -> None:
    cc = _cc()
    spoken = " ".join(words_list) + "."
    camp_title = f"Pat Ridge {bracket} {pipe}"
    titles = [camp_title]

    cleaned1 = cc.clean_labels(f"The {words_list[0]} {bracket} {pipe}", titles)
    assert cc.clean_labels(cleaned1, titles) == cleaned1

    q1 = cc.quote(spoken, title_limit)
    assert cc.quote(q1, title_limit) == q1

    def w1(_w: str, _k: list[str]):
        if writer_mode == "good":
            return (f"The {words_list[0]} {words_list[1]}", f"Watch the {words_list[0]} {words_list[1]} story.")
        if writer_mode == "none":
            return None
        return ("Zorblax spent $999,999", "Zorblax spent $999,999")

    t1, c1 = cc.settle(spoken, ["Pat Ridge"], titles, w1, title_limit=title_limit, caption_limit=caption_limit)
    t2, c2 = cc.settle(
        spoken,
        ["Pat Ridge"],
        titles,
        lambda _w, _k: (t1, c1),
        title_limit=title_limit,
        caption_limit=caption_limit,
    )
    assert (t2, c2) == (t1, c1)

    ex_id = next(_EX_COUNTER)
    _, cfg, conn = _make_world(tmp_path / f"cq8_{ex_id}", monkeypatch)
    with closing(conn):
        camp = make_campaign(id=f"cr-cq8-{ex_id}", title=camp_title, ends_at=FAR_FUTURE)
        rec = _seed_clip(
            conn,
            cfg,
            camp,
            clip_id=f"clip-cq8-{ex_id}",
            title=camp_title,
            caption_text=f"Bad caption {bracket}\n\nCredit: Pat Ridge\n\n#acme #ad",
            hashtags=["#acme", "#ad"],
        )
        monkeypatch.setattr(cc, "words_of", lambda _conn, _cfg, _c: spoken)
        cc.check_clip(conn, cfg, rec.id, writer=w1)
        first = db.get_clip(conn, rec.id)
        status1 = _clip_row_status(conn, rec.id)
        assert first is not None

        cc.check_clip(
            conn,
            cfg,
            rec.id,
            writer=lambda _w, _k: (first.title, _lead_line(first.caption_text)),
        )
        second = db.get_clip(conn, rec.id)
        assert second is not None
        assert second.title == first.title
        assert second.caption_text == first.caption_text
        assert second.hashtags == first.hashtags
        assert _clip_row_status(conn, rec.id) == status1
