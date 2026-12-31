"""Independent rule tests for drafted appeal text (AP6, AP14, AP17, and proof-pages 500-char/PDF rules).

All text constraints (whole sentences, number provenance, honest attachments, no human-made
claims, no unmade-accusation defense, verbatim quotes, verbatim about text, AP14 Instagram
account-number isolation, 500-char field limit, and full letter on PDF page 1) are verified
without using product helpers to compute expected outputs.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import appeal, appealread

CR_EXACT_QUOTE = (
    "A rule that only lives in a chat or a separate document isn't a valid reason to reject."
)
YT_EXACT_QUOTE = (
    "Views will count the number of times a Short starts to play or replay, "
    "with no minimum watch time requirement."
)
FIELD_MAX_CHARS = 500

_NUM_TOKEN_RE = re.compile(r"\b\d[\d,]*(?:\.\d+)?\b")
_FILENAME_RE = re.compile(r"\b[A-Za-z0-9_.-]+\.(?:pdf|mp4|mov|webm|png|jpg|jpeg|webp)\b", re.I)

_FORBIDDEN_HUMAN_CLAIMS = (
    "manually",
    "by hand",
    "hand-edited",
    "hand edited",
    "handmade",
    "hand made",
    "human-edited",
    "human edited",
    "personally edited",
    "personally made",
    "personally posted",
    "i edited",
    "i made this",
    "i posted",
    "our editor made",
    "edited by a person",
)


def _norm_nums_from_text(text: str) -> set[float]:
    out: set[float] = set()
    for tok in _NUM_TOKEN_RE.findall(text or ""):
        try:
            out.add(float(tok.replace(",", "")))
        except ValueError:
            pass
    return out


def _collect_allowed_numbers(evidence: dict, verdict_info: dict, about: str) -> set[float]:
    allowed: set[float] = set()

    def walk(obj: object) -> None:
        if isinstance(obj, bool) or obj is None:
            return
        if isinstance(obj, (int, float)):
            allowed.add(float(obj))
            allowed.add(round(float(obj), 1))
            allowed.add(float(int(obj)))
        elif isinstance(obj, str):
            allowed.update(_norm_nums_from_text(obj))
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if k == "upload_files":
                    for item in (v if isinstance(v, list) else []):
                        if isinstance(item, dict) and item.get("path"):
                            allowed.update(_norm_nums_from_text(Path(str(item["path"])).name))
                    continue
                if k == "studio_analytics" and isinstance(v, dict):
                    # AP14: account-level IG keys are NEVER allowed as clip numbers
                    for sk, sv in v.items():
                        if str(sk).startswith("account"):
                            continue
                        walk(sv)
                    continue
                walk(v)
        elif isinstance(obj, (list, tuple, set)):
            for x in obj:
                walk(x)

    walk(evidence)
    walk(verdict_info)
    walk(about)
    uploads = evidence.get("upload_files") or []
    for n in range(1, len(uploads) + 1):
        allowed.add(float(n))
    return allowed


def _make_evidence(
    *,
    category: str = "engagement",
    platform: str = "youtube",
    note: str = "Low engagement / suspected botted views",
    views: int = 29400,
    likes: int = 82,
    comments: int = 5,
    studio: dict | None = None,
    upload_files: list[dict] | None = None,
    clip: dict | None = None,
    account_followers: int | None = None,
    campaign_title: str = "Foltyn Clipping",
) -> dict:
    st_data = (
        dict(studio)
        if studio is not None
        else {
            "views": views,
            "engaged_views": 14700,
            "engaged_view_rate_pct": 50.0,
            "stayed_to_watch_pct": 74.3,
            "avg_view_duration_s": 22,
            "duration_s": 29,
            "watch_time_hours": 142.5,
            "traffic_sources": {"shorts_feed": 94.2, "youtube_search": 3.1, "external": 1.2},
            "organic_share_pct": 97.3,
            "external_plus_direct_pct": 1.2,
            "t1_share_pct": 66.4,
        }
    )
    return {
        "submission": {
            "category": category,
            "platform": platform,
            "campaign_title": campaign_title,
            "rejection_note": note,
        },
        "public_metrics": {
            "views": views,
            "likes": likes,
            "comments": comments,
            **({"account_followers": account_followers} if account_followers is not None else {}),
        },
        "studio_analytics": st_data,
        "clip": (
            dict(clip)
            if clip is not None
            else {"caption": "Clutch highlight #ad", "title": "Clutch highlight", "duration_s": 29}
        ),
        "upload_files": (
            list(upload_files)
            if upload_files is not None
            else [
                {"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 115000},
                {"kind": "screenshot", "path": "/tmp/reach_tab.png", "bytes": 42000},
            ]
        ),
        "account_followers": account_followers,
    }


def _assert_whole_sentences(text: str, *, allow_ellipsis: bool = False) -> None:
    stripped = text.strip()
    assert stripped, "Draft must not be empty"
    assert "\u2014" not in stripped, "Draft must never contain an em dash"
    if not allow_ellipsis:
        assert "..." not in stripped, "Draft must not truncate with ellipsis"
    assert stripped[-1] in ".!?\"'", f"Draft does not end on a complete sentence boundary: {stripped[-40:]!r}"


# ---------------------------------------------------------------------------
# Property-based checks across generated inputs (AP6, AP17)
# ---------------------------------------------------------------------------
@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    category=st.sampled_from(["engagement", "brief_rule", "follower_req", "disclosure", "no_reason", "other"]),
    verdict=st.sampled_from(["strong", "weak", "rule_not_on_campaign_page"]),
    platform=st.sampled_from(["youtube", "instagram"]),
    views=st.integers(min_value=500, max_value=2500000),
    likes=st.integers(min_value=1, max_value=50000),
    comments=st.integers(min_value=0, max_value=5000),
    organic=st.floats(min_value=60.0, max_value=99.5, allow_nan=False, allow_infinity=False),
    about_present=st.booleans(),
    note_reps=st.integers(min_value=1, max_value=4),
    num_files=st.integers(min_value=0, max_value=5),
)
def test_generated_drafts_obey_sentences_numbers_attachments_about_and_human_rule(
    category: str,
    verdict: str,
    platform: str,
    views: int,
    likes: int,
    comments: int,
    organic: float,
    about_present: bool,
    note_reps: int,
    num_files: int,
) -> None:
    note_base = {
        "engagement": "Low engagement and suspected botted views.",
        "brief_rule": "Clip did not meet brief requirements.",
        "follower_req": "Account under minimum 5,000 followers.",
        "disclosure": "Missing paid promotion disclosure (#ad).",
        "no_reason": "Rejected.",
        "other": "Rejected by reviewer.",
    }[category]
    note = " ".join([note_base] * note_reps)
    about = "Channel publishes gaming highlights from official stream VODs." if about_present else ""

    all_pool = [
        {"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 50000},
        {"kind": "screen_recording", "path": "/tmp/studio_walkthrough.mp4", "bytes": 900000},
        {"kind": "screenshot", "path": "/tmp/shot_reach.png", "bytes": 30000},
        {"kind": "screenshot", "path": "/tmp/shot_engage.png", "bytes": 31000},
        {"kind": "screenshot", "path": "/tmp/shot_audience.png", "bytes": 32000},
    ]
    uploads = all_pool[:num_files]
    not_uploaded = [Path(f["path"]).name for f in all_pool[num_files:]]

    studio = (
        {
            "views": views,
            "engaged_views": max(1, views // 2),
            "stayed_to_watch_pct": 71.4,
            "avg_view_duration_s": 19,
            "duration_s": 28,
            "watch_time_hours": 88.6,
            "traffic_sources": {"shorts_feed": round(organic, 1), "external": 1.5},
            "organic_share_pct": round(organic, 1),
            "external_plus_direct_pct": 1.5,
        }
        if platform == "youtube"
        else {}
    )
    ev = _make_evidence(
        category=category,
        platform=platform,
        note=note,
        views=views,
        likes=likes,
        comments=comments,
        studio=studio,
        upload_files=uploads,
        account_followers=6200 if category == "follower_req" else None,
    )
    vinfo = {
        "verdict": verdict,
        "reasons": ["Measured evidence supports the clip."],
        "rule_location": "linked_doc_only" if verdict == "rule_not_on_campaign_page" else "campaign_page",
    }

    draft = appeal.draft_appeal(ev, vinfo, about=about)

    # 1. Whole sentences only
    _assert_whole_sentences(draft)

    # 2. Every number in draft equals a number supplied in inputs
    allowed = _collect_allowed_numbers(ev, vinfo, about)
    found_nums = _norm_nums_from_text(draft)
    for num in found_nums:
        assert any(abs(num - a) <= 0.11 for a in allowed), (
            f"Unproven number {num} appeared in draft: {draft!r}"
        )

    # 3. Honest attachments: only files in upload_files may be named
    uploaded_names = {Path(f["path"]).name for f in uploads}
    mentioned_files = set(_FILENAME_RE.findall(draft))
    assert mentioned_files <= uploaded_names, (
        f"Draft named files not in upload_files: {mentioned_files - uploaded_names}"
    )
    for dropped_name in not_uploaded:
        assert dropped_name not in draft
    if not uploads:
        assert "attached" not in draft.lower()
        assert "recording" not in draft.lower()
    elif not any(f["kind"] == "screen_recording" for f in uploads):
        assert "recording" not in draft.lower()

    # 4. Never says a person made or posted the clip by hand
    low = draft.lower()
    for phrase in _FORBIDDEN_HUMAN_CLAIMS:
        assert phrase not in low, f"Forbidden human-authorship phrase {phrase!r} in draft: {draft!r}"

    # 5. About text unchanged verbatim when present
    if about:
        assert about in draft, f"About text was altered or dropped! about={about!r} draft={draft!r}"


# ---------------------------------------------------------------------------
# AP6: Never answers an accusation that was not made
# ---------------------------------------------------------------------------
def test_never_answers_unmade_accusations() -> None:
    # 1. Disclosure rejection -> must NOT talk about botted views, YouTube view counting, or traffic sources
    ev_disc = _make_evidence(
        category="disclosure",
        platform="youtube",
        note="Missing paid promotion disclosure (#ad)",
        clip={"caption": "Clutch highlight #ad", "title": "Clutch highlight", "paid_label": True},
    )
    d_disc = appeal.draft_appeal(ev_disc, {"verdict": "strong", "reasons": ["Paid disclosure is present."]}, about="")
    for taboo in ("botted", "fake view", "youtube counts views", "shorts feed", "organic traffic", "follower"):
        assert taboo not in d_disc.lower(), f"Disclosure appeal answered unmade accusation {taboo!r}: {d_disc!r}"

    # 2. Follower requirement rejection -> must NOT talk about botting, YouTube view counting, or disclosure
    ev_foll = _make_evidence(
        category="follower_req",
        platform="youtube",
        note="Account below minimum 5,000 followers",
        account_followers=8400,
    )
    d_foll = appeal.draft_appeal(ev_foll, {"verdict": "strong", "reasons": ["Account has 8,400 followers."]}, about="")
    for taboo in ("botted", "fake view", "youtube counts views", "paid promotion", "#ad"):
        assert taboo not in d_foll.lower(), f"Follower appeal answered unmade accusation {taboo!r}: {d_foll!r}"

    # 3. Brief rule (clip duration) rejection -> must NOT talk about botting, YouTube view counting, or disclosure
    ev_dur = _make_evidence(
        category="brief_rule",
        platform="youtube",
        note="Clip duration was outside the 15-45s requirement",
        clip={"caption": "Highlight #ad", "title": "Highlight", "duration_s": 28},
    )
    d_dur = appeal.draft_appeal(ev_dur, {"verdict": "strong", "reasons": ["Clip duration is 28s."]}, about="")
    for taboo in ("botted", "fake view", "youtube counts views", "paid promotion", "follower"):
        assert taboo not in d_dur.lower(), f"Duration appeal answered unmade accusation {taboo!r}: {d_dur!r}"

    # 4. Engagement rejection -> must NOT defend against disclosure or follower accusations
    ev_eng = _make_evidence(
        category="engagement",
        platform="youtube",
        note="Low engagement rate on clip",
    )
    d_eng = appeal.draft_appeal(ev_eng, {"verdict": "strong", "reasons": ["97.3% organic traffic."]}, about="")
    for taboo in ("paid promotion", "#ad", "follower"):
        assert taboo not in d_eng.lower(), f"Engagement appeal answered unmade accusation {taboo!r}: {d_eng!r}"


# ---------------------------------------------------------------------------
# AP17: Word-for-word quotes and drop-order priority under tight space
# ---------------------------------------------------------------------------
def test_ap17_rule_not_on_campaign_page_quotes_content_rewards_verbatim() -> None:
    ev = _make_evidence(
        category="engagement",
        platform="youtube",
        note="Engagement rate below 3% minimum",
    )
    draft = appeal.draft_appeal(
        ev,
        {
            "verdict": "rule_not_on_campaign_page",
            "reasons": ["The 3% engagement minimum appears only in a linked Google Doc."],
            "rule_location": "linked_doc_only",
        },
        about="",
    )
    assert CR_EXACT_QUOTE in draft, f"Missing verbatim Content Rewards quote in: {draft!r}"
    _assert_whole_sentences(draft)


def test_ap17_youtube_engagement_quotes_youtube_verbatim_and_drops_quote_before_numbers() -> None:
    ev = _make_evidence(
        category="engagement",
        platform="youtube",
        note="Rejected due to low engagement / views without likes",
        views=29400,
        likes=82,
        comments=5,
        upload_files=[{"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 115000}],
    )
    # 1. Roomy engagement draft -> verbatim YouTube quote present alongside numbers
    draft_roomy = appeal.draft_appeal(ev, {"verdict": "strong", "reasons": []}, about="")
    assert YT_EXACT_QUOTE in draft_roomy, f"Missing verbatim YouTube quote in: {draft_roomy!r}"
    assert "29,400" in draft_roomy

    # 2. Tight room (when optional blocks are dropped to fit budget):
    #    YouTube quote MUST be dropped BEFORE measured numbers are dropped
    base_len = len(draft_roomy)
    tight_about = " ".join(["Creator account context with steady audience retention."] * 10)
    draft_tight = appeal.draft_appeal(ev, {"verdict": "strong", "reasons": []}, about=tight_about)
    if len(draft_tight) < base_len + len(tight_about):
        if YT_EXACT_QUOTE not in draft_tight:
            assert "29,400" in draft_tight, "Measured numbers block was dropped before YouTube quote!"
    _assert_whole_sentences(draft_tight)

    # 3. Instagram engagement rejection -> must NOT quote YouTube's Shorts view-counting rule
    ev_ig = _make_evidence(
        category="engagement",
        platform="instagram",
        note="Low engagement on Reel",
        studio={},
    )
    draft_ig = appeal.draft_appeal(ev_ig, {"verdict": "weak", "reasons": []}, about="")
    assert YT_EXACT_QUOTE not in draft_ig


# ---------------------------------------------------------------------------
# AP6: About text verbatim preservation
# ---------------------------------------------------------------------------
def test_about_text_preserved_verbatim_with_exact_punctuation_and_casing() -> None:
    about = "Partner ID 42: clips come from official VOD streams (Clips Team, EST)."
    ev = _make_evidence(category="engagement", platform="youtube", note="Low engagement")
    draft = appeal.draft_appeal(ev, {"verdict": "strong", "reasons": []}, about=about)
    assert about in draft
    _assert_whole_sentences(draft)


# ---------------------------------------------------------------------------
# AP14: Instagram account-level dashboard numbers NEVER appear as clip metrics
# ---------------------------------------------------------------------------
def test_ap14_instagram_account_numbers_never_appear_in_draft_as_clip_numbers() -> None:
    ev = _make_evidence(
        category="engagement",
        platform="instagram",
        note="Low engagement on submitted Reel",
        views=4100,
        likes=65,
        comments=4,
        studio={
            "accounts_reached": 987654,
            "accounts_engaged": 123456,
            "account_views": 777888,
            "account_likes": 54321,
            "account_comments": 9876,
            "account_shares": 4321,
            "platform": "instagram",
        },
        upload_files=[{"kind": "screenshot", "path": "/tmp/ig_professional_dashboard.png", "bytes": 45000}],
    )
    draft = appeal.draft_appeal(ev, {"verdict": "weak", "reasons": []}, about="")
    for acct_num in ("987,654", "987654", "123,456", "123456", "777,888", "777888", "54,321", "54321", "9,876", "9876"):
        assert acct_num not in draft, f"AP14 violated: Instagram account number {acct_num} leaked into draft: {draft!r}"
    assert "4,100" in draft
    _assert_whole_sentences(draft)


# ---------------------------------------------------------------------------
# Waiting for branch proof-pages:
# 1. Field text at most 500 characters in whole sentences (textarea maxlength=500).
# 2. Full appeal letter rendered as page 1 of the PDF.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("category", ["engagement", "brief_rule", "follower_req", "disclosure", "no_reason"])
@pytest.mark.parametrize("verdict", ["strong", "rule_not_on_campaign_page"])
def test_proof_pages_field_text_at_most_500_chars_in_whole_sentences(category: str, verdict: str) -> None:
    about = "Official clips channel publishing stream highlights since 2025."
    ev = _make_evidence(
        category=category,
        platform="youtube",
        note="Rejected due to low engagement and suspected botted views on the submitted clip.",
        views=29400,
        likes=82,
        comments=5,
        account_followers=8500,
        upload_files=[
            {"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 115000},
            {"kind": "screen_recording", "path": "/tmp/studio_walkthrough.mp4", "bytes": 800000},
            {"kind": "screenshot", "path": "/tmp/shot_reach.png", "bytes": 30000},
        ],
    )
    vinfo = {
        "verdict": verdict,
        "reasons": ["Studio traffic sources confirm 97.3% organic Shorts feed views."],
        "rule_location": "linked_doc_only" if verdict == "rule_not_on_campaign_page" else "campaign_page",
    }
    draft = appeal.draft_appeal(ev, vinfo, about=about)
    assert len(draft) <= FIELD_MAX_CHARS, (
        f"Appeal field text must be <= {FIELD_MAX_CHARS} chars for Content Rewards maxlength=500 "
        f"(got {len(draft)} chars)"
    )
    _assert_whole_sentences(draft)
    assert about in draft


def test_proof_pages_very_long_about_never_cuts_mid_sentence_and_fits_500() -> None:
    sentences = [f"Account detail sentence number {i} explains our publishing workflow cleanly." for i in range(1, 15)]
    huge_about = " ".join(sentences)
    assert len(huge_about) > FIELD_MAX_CHARS
    ev = _make_evidence(category="engagement", platform="youtube", note="Low engagement")
    draft = appeal.draft_appeal(ev, {"verdict": "strong", "reasons": []}, about=huge_about)
    assert len(draft) <= FIELD_MAX_CHARS, f"Got {len(draft)} chars (limit {FIELD_MAX_CHARS})"
    _assert_whole_sentences(draft)


def _extract_pdf_page_count(pdf_bytes: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b(?!s)", pdf_bytes))


def test_proof_pages_full_letter_is_page_1_of_pdf(tmp_path: Path) -> None:
    """When building the appeal PDF with a full appeal letter, page 1 holds the full letter."""
    from PIL import Image, ImageDraw

    sig = inspect.signature(appealread.build_rich_studio_pdf)
    letter_param = next(
        (p for p in sig.parameters if p in ("letter", "full_letter", "appeal_letter", "cover_letter", "draft")),
        None,
    )
    assert letter_param is not None, (
        "build_rich_studio_pdf must accept a full appeal letter parameter to render it as page 1 of the PDF"
    )

    shot = tmp_path / "reach.png"
    im = Image.new("RGB", (400, 240), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    for x in range(20, 380, 20):
        dr.rectangle([(x, 30), (x + 12, 200)], fill=(20, 80, 190))
    im.save(shot)

    clips = [
        {
            "campaign_title": "Foltyn Clipping",
            "account_id": "yt_main",
            "title": "Clutch Highlight",
            "post_url": "https://www.youtube.com/shorts/AbCdEf12345",
            "posted_at": "2026-12-20T10:00:00+00:00",
            "views": 29400,
            "screenshots": [str(shot)],
        }
    ]
    full_letter = (
        "Full Appeal Letter Marker UNIQUE_LETTER_98765. "
        "Measured YouTube Studio views: 29,400 with 94.2% Shorts feed traffic."
    )
    pdf_without = appealread.build_rich_studio_pdf(tmp_path / "without.pdf", clips)
    pdf_with = appealread.build_rich_studio_pdf(
        tmp_path / "with_letter.pdf", clips, **{letter_param: full_letter}
    )
    raw_without = pdf_without.read_bytes()
    raw_with = pdf_with.read_bytes()
    assert b"/AutoclipLetterPage 1" not in raw_without
    assert b"/AutoclipLetterPage 1" in raw_with
    assert _extract_pdf_page_count(raw_with) >= 2
    assert pdf_with.stat().st_size <= 10 * 1024 * 1024
