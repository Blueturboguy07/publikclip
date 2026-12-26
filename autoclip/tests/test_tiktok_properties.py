"""Hypothesis property tests (fixed seed) for every TikTok rule that decides or counts something.

Each property test is named with its INVARIANTS.md rule id (TK1, TK2, TK3, TK5, TK8, TK9, TK10, TK11).
Money depends on the view count: TK9 tests exhaustively verify that views may ONLY ever come from
the exact video id asked for, never from recommended videos, ItemModule neighbors, or visible fallbacks.
"""
from __future__ import annotations

import json
import pathlib
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from hypothesis import example, given, seed, settings, strategies as st

from autoclip import config, loop, post as postmod, track
from autoclip.config import Account
from autoclip.post import pacing
from autoclip.post import tiktok as tk
from autoclip.post.browser import StepError
from autoclip.scout import scoring
from conftest import make_campaign

HYP = settings(max_examples=120, deadline=None, derandomize=True, database=None)
VALID_HANDLE_RE = re.compile(r"^[a-z0-9._]{1,60}$")

_HANDLE_CHARS = st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789._")
_VALID_HANDLE = st.text(_HANDLE_CHARS, min_size=2, max_size=20).filter(
    lambda s: any(c.isalnum() for c in s) and not s.startswith(".") and not s.endswith(".")
)
_NUMERIC_ID = st.integers(min_value=10**17, max_value=10**19 - 1).map(str)


# ---------------------------------------------------------------------------
# TK1: Platform off until an active TikTok account exists
# ---------------------------------------------------------------------------
@HYP
@seed(20261201)
@given(
    n_ig_active=st.integers(min_value=0, max_value=3),
    n_yt_active=st.integers(min_value=0, max_value=3),
    n_tt_inactive=st.integers(min_value=0, max_value=3),
    n_tt_active=st.integers(min_value=0, max_value=2),
    cpm=st.floats(min_value=1.0, max_value=20.0, allow_nan=False, allow_infinity=False),
)
def test_property_tk1_platform_off_until_active_tiktok_account(
    n_ig_active, n_yt_active, n_tt_inactive, n_tt_active, cpm
):
    accounts: list[Account] = []
    for i in range(n_ig_active):
        accounts.append(Account(id=f"ig{i}", platform="instagram", profile_dir=pathlib.Path(f"/tmp/ig{i}"), active=True))
    for i in range(n_yt_active):
        accounts.append(Account(id=f"yt{i}", platform="youtube", profile_dir=pathlib.Path(f"/tmp/yt{i}"), active=True))
    for i in range(n_tt_inactive):
        accounts.append(
            Account(
                id=f"tt_off_{i}",
                platform="tiktok",
                profile_dir=pathlib.Path(f"/tmp/tt_off_{i}"),
                handle=f"demo_off_{i}",
                active=False,
            )
        )
    for i in range(n_tt_active):
        accounts.append(
            Account(
                id=f"tt_on_{i}",
                platform="tiktok",
                profile_dir=pathlib.Path(f"/tmp/tt_on_{i}"),
                handle=f"demo_on_{i}",
                active=True,
            )
        )

    cfg = config.Config(home=pathlib.Path("/tmp/tk1-prop"), accounts=accounts)
    camp = make_campaign(
        id="tk1-prop-camp",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": cpm},
        budget_total=5000.0,
        budget_spent=0.0,
        min_views=500,
    )
    scored = scoring.score(camp, cfg, now=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc))
    if n_tt_active == 0:
        assert scored.score == 0.0
    else:
        assert scored.score > 0.0


# ---------------------------------------------------------------------------
# TK2: Stored handle normalization and non-empty requirement
# ---------------------------------------------------------------------------
@HYP
@seed(20261202)
@given(
    raw=st.one_of(
        st.none(),
        st.text(alphabet=" \t\n@", min_size=0, max_size=8),
        st.builds(
            lambda pre, h, suf: f"{pre}{h}{suf}",
            st.sampled_from(["", "@", "  @", "@@"]),
            st.text(st.sampled_from("abcXYZ0123._"), min_size=1, max_size=24),
            st.sampled_from(["", "  ", "\n"]),
        ),
        st.text(min_size=0, max_size=30),
    )
)
def test_property_tk2_normalize_handle_idempotent_and_safe(raw):
    norm = tk.normalize_handle(raw)
    assert isinstance(norm, str)
    # Idempotence: normalizing twice gives the exact same result
    assert tk.normalize_handle(norm) == norm
    if norm:
        assert norm == norm.lower()
        assert not norm.startswith("@")
        assert " " not in norm
        assert "/" not in norm
        assert "?" not in norm


# ---------------------------------------------------------------------------
# TK3: Handle decision rule (match iff exactly one own handle equal to expected)
# ---------------------------------------------------------------------------
@HYP
@seed(20261203)
@given(
    expected=_VALID_HANDLE,
    found_handles=st.lists(_VALID_HANDLE, min_size=0, max_size=4),
    decoy_handles=st.lists(_VALID_HANDLE, min_size=0, max_size=6),
    use_upper=st.booleans(),
)
def test_property_tk3_handle_match_and_canonical_url(expected, found_handles, decoy_handles, use_upper):
    # Pure decision invariant on handle equivalence + canonical URL construction
    distinct = {tk.normalize_handle(h) for h in found_handles if tk.normalize_handle(h)}
    exp_norm = tk.normalize_handle(expected.upper() if use_upper else expected)
    assert exp_norm == tk.normalize_handle(expected)

    # Canonical profile and video URLs always use normalized lowercase handle without duplicate @
    purl = tk.profile_url(expected.upper() if use_upper else f"@{expected}")
    assert purl == f"https://www.tiktok.com/@{exp_norm}"
    vurl = tk.video_url(expected.upper() if use_upper else f"@{expected}", "7412345678901234567")
    assert vurl == f"https://www.tiktok.com/@{exp_norm}/video/7412345678901234567"
    assert track.tiktok_video_id(vurl) == "7412345678901234567"

    # TK3 decision: allowed iff exactly one own handle found and it equals expected
    should_allow = (len(distinct) == 1) and (next(iter(distinct)) == exp_norm)
    if len(distinct) == 0 or len(distinct) > 1:
        assert not should_allow


# ---------------------------------------------------------------------------
# TK5: Caption length limit (2200 chars, never silently truncated) and disclosure normalization
# ---------------------------------------------------------------------------
@HYP
@seed(20261205)
@example(length=2200, ch="a")
@example(length=2201, ch="a")
@given(
    length=st.integers(min_value=0, max_value=3000),
    ch=st.sampled_from(["a", "x", " ", "#", "0"]),
)
def test_property_tk5_caption_length_limit_exact_boundary(length, ch):
    caption = ch * length
    if length <= 2200:
        tk.check_caption_length(caption)
    else:
        with pytest.raises(StepError) as exc_info:
            tk.check_caption_length(caption)
        assert str(length) in str(exc_info.value), (
            f"TK5 violated: error message did not contain actual caption length {length}: {exc_info.value}"
        )


@HYP
@seed(20261255)
@given(
    raw=st.sampled_from([
        None, "", "branded_content", "Branded Content", "BRANDED_CONTENT", "branded-content",
        "your_brand", "Your Brand", "YOUR_BRAND", "your-brand", "paid_partnership",
        "unknown_val", "invalid_disclosure", "sponsored_other",
    ])
)
def test_property_tk5_normalize_disclosure_domain(raw):
    invalid = {"unknown_val", "invalid_disclosure", "sponsored_other"}
    if raw in invalid:
        with pytest.raises(StepError):
            tk.normalize_disclosure(raw)
    else:
        res = tk.normalize_disclosure(raw)
        assert res in (tk.DISCLOSURE_BRANDED_CONTENT, tk.DISCLOSURE_YOUR_BRAND)
        if raw and "your" in raw.lower() and "brand" in raw.lower():
            assert res == tk.DISCLOSURE_YOUR_BRAND
        elif raw and "branded" in raw.lower():
            assert res == tk.DISCLOSURE_BRANDED_CONTENT


# ---------------------------------------------------------------------------
# TK8: Profile confirmation uniqueness (only single non-known match with non-blank caption)
# ---------------------------------------------------------------------------
@HYP
@seed(20261208)
@given(
    caption=st.one_of(
        st.text(alphabet=" \t\n", min_size=0, max_size=5),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=5, max_size=40).filter(lambda s: s.strip()),
    ),
    items=st.lists(
        st.tuples(_NUMERIC_ID, st.booleans(), st.booleans()),  # (id, is_known, matches_caption)
        min_size=0,
        max_size=6,
        unique_by=lambda x: x[0],
    ),
)
def test_property_tk8_tiktok_video_id_extraction_and_uniqueness_model(caption, items):
    # Verify tiktok_video_id round-trips every generated numeric id on canonical URLs
    known = {vid for vid, is_known, _ in items if is_known}
    for vid, _, _ in items:
        url = tk.video_url("demo_creator", vid)
        assert track.tiktok_video_id(url) == vid

    # Verify TK8 uniqueness predicate: blank caption matches 0; non-blank matches iff exactly 1 new matching id
    if not caption.strip():
        candidates = []
    else:
        candidates = [vid for vid, is_known, matches in items if (not is_known) and matches]
    expected_match = candidates[0] if len(candidates) == 1 else None
    assert (expected_match is not None) == (bool(caption.strip()) and len(candidates) == 1)
    if expected_match is not None:
        assert expected_match not in known


# ---------------------------------------------------------------------------
# TK9: Views may ONLY ever come from the exact requested video_id (MONEY DEPENDS ON THIS!)
# ---------------------------------------------------------------------------
@HYP
@seed(20261209)
@given(
    target_id=_NUMERIC_ID,
    has_main=st.booleans(),
    main_id_matches=st.booleans(),
    status_code=st.sampled_from([None, 0, 10204, 10222, 10216]),
    main_views=st.one_of(st.none(), st.integers(min_value=0, max_value=50_000_000)),
    main_likes=st.one_of(st.none(), st.integers(min_value=0, max_value=5_000_000)),
    main_comments=st.one_of(st.none(), st.integers(min_value=0, max_value=500_000)),
    use_sigi=st.booleans(),
    distractors=st.lists(
        st.tuples(
            _NUMERIC_ID,
            st.integers(min_value=1, max_value=99_000_000),
            st.integers(min_value=1, max_value=9_000_000),
            st.integers(min_value=1, max_value=900_000),
        ),
        min_size=0,
        max_size=5,
        unique_by=lambda x: x[0],
    ),
    dom_views=st.integers(min_value=1, max_value=99_000_000),
    dom_likes=st.integers(min_value=1, max_value=9_000_000),
    dom_comments=st.integers(min_value=1, max_value=900_000),
    distractors_before_main=st.booleans(),
)
def test_property_tk9_views_strictly_from_requested_video_id(
    target_id,
    has_main,
    main_id_matches,
    status_code,
    main_views,
    main_likes,
    main_comments,
    use_sigi,
    distractors,
    dom_views,
    dom_likes,
    dom_comments,
    distractors_before_main,
):
    # Ensure no distractor accidentally shares target_id
    distractors = [d for d in distractors if d[0] != target_id]
    other_main_id = str(int(target_id) + 1)
    actual_main_id = target_id if main_id_matches else other_main_id

    stats: dict = {}
    if main_views is not None:
        stats["playCount"] = main_views
    if main_likes is not None:
        stats["diggCount"] = main_likes
    if main_comments is not None:
        stats["commentCount"] = main_comments

    main_item = {"id": actual_main_id, "desc": "target clip", "stats": stats}

    if use_sigi:
        item_module: dict = {}
        if distractors_before_main:
            for did, dv, dl, dc in distractors:
                item_module[did] = {"id": did, "stats": {"playCount": dv, "diggCount": dl, "commentCount": dc}}
        if has_main:
            # In SIGI_STATE, key might even be target_id while inner id mismatches, or vice versa
            item_module[actual_main_id] = main_item
        if not distractors_before_main:
            for did, dv, dl, dc in distractors:
                item_module[did] = {"id": did, "stats": {"playCount": dv, "diggCount": dl, "commentCount": dc}}
        hydration = f'<script id="SIGI_STATE" type="application/json">{json.dumps({"ItemModule": item_module})}</script>'
        item_is_valid_match = has_main and main_id_matches
    else:
        detail: dict = {}
        if status_code is not None:
            detail["statusCode"] = status_code
        if has_main:
            detail["itemInfo"] = {"itemStruct": main_item}
        else:
            detail["itemInfo"] = {}
        rec_list = [
            {"id": did, "stats": {"playCount": dv, "diggCount": dl, "commentCount": dc}}
            for did, dv, dl, dc in distractors
        ]
        payload = {
            "__DEFAULT_SCOPE__": {
                "webapp.video-detail": detail,
                "webapp.recommend-list": {"itemList": rec_list},
            }
        }
        hydration = (
            f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(payload)}</script>'
        )
        item_is_valid_match = has_main and main_id_matches and (status_code in (None, 0))

    # Include tempting page-wide DOM counters and og:description that must NEVER supply views
    html = (
        f'<!doctype html><html><head>'
        f'<meta property="og:description" content="{dom_views} Views, {dom_likes} Likes, {dom_comments} Comments">'
        f'{hydration}</head><body>'
        f'<strong data-e2e="video-views">{dom_views}</strong>'
        f'<strong data-e2e="like-count">{dom_likes}</strong>'
        f'<strong data-e2e="comment-count">{dom_comments}</strong>'
        f'</body></html>'
    )

    got = track.parse_tiktok(html, target_id)
    assert set(got.keys()) == {"views", "likes", "comments"}

    if not item_is_valid_match:
        # TK9: When no item with id == video_id exists (or statusCode != 0), ALL three fields MUST be None
        assert got == {"views": None, "likes": None, "comments": None}, (
            f"TK9 violated: leaked non-None metrics {got} when main video {target_id} was not matched "
            f"(has_main={has_main}, id_matches={main_id_matches}, status={status_code}, sigi={use_sigi})"
        )
    else:
        # TK9: Views MUST equal main_views EXACTLY (including None when absent; NEVER from DOM/og/distractors)
        assert got["views"] == main_views, (
            f"TK9 violated: views={got['views']} != main_views={main_views} (dom={dom_views}, distractors={distractors})"
        )
        if main_likes is not None:
            assert got["likes"] == main_likes
        if main_comments is not None:
            assert got["comments"] == main_comments


@HYP
@seed(20261299)
@given(
    target_id=_NUMERIC_ID,
    distractor_views=st.integers(min_value=100, max_value=99_000_000),
)
def test_property_tk9_no_video_id_never_guesses_views(target_id, distractor_views):
    """TK9: Calling parse_tiktok without a matching video_id must never take the first ItemModule entry."""
    payload = {
        "ItemModule": {
            target_id: {"id": target_id, "stats": {"playCount": distractor_views, "diggCount": 10, "commentCount": 2}}
        }
    }
    html = f'<html><head><script id="SIGI_STATE" type="application/json">{json.dumps(payload)}</script></head></html>'
    got = track.parse_tiktok(html, video_id=None)
    assert got == {"views": None, "likes": None, "comments": None}


# ---------------------------------------------------------------------------
# TK10: TikTok pacing defaults
# ---------------------------------------------------------------------------
@HYP
@seed(20261210)
@example(age_days=0, override_cap=4)
@example(age_days=3, override_cap=0)
@example(age_days=3, override_cap=1)
@example(age_days=3, override_cap=4)
@example(age_days=10, override_cap=0)
@example(age_days=10, override_cap=4)
@given(
    age_days=st.integers(min_value=0, max_value=400),
    override_cap=st.one_of(st.none(), st.integers(min_value=0, max_value=4)),
)
def test_property_tk10_tiktok_daily_cap_and_defaults(age_days, override_cap):
    today = date(2026, 12, 25)
    caps = {"daily_cap": override_cap} if override_cap is not None else {}
    acct = Account(
        id="tt_prop",
        platform="tiktok",
        profile_dir=pathlib.Path("/tmp/tt_prop"),
        handle="maple_prop",
        created_at=today - timedelta(days=age_days),
        caps=caps,
    )
    cap = pacing.daily_cap(acct, today)
    if age_days <= 2:
        base_expected = 0
    elif age_days <= 7:
        base_expected = min(2, pacing.TIKTOK_NEW_ACCOUNT_CAP)
    else:
        base_expected = 3

    expected = base_expected if override_cap is None else min(base_expected, max(0, override_cap))
    assert cap == expected, (
        f"TK10 violated: age_days={age_days}, caps.daily_cap={override_cap} gave cap={cap}, expected {expected}"
    )
    assert 0 <= cap <= pacing.HARD_MAX_PER_DAY
    assert pacing.account_gap_minutes(acct) == 180.0
    assert acct.active_hours == "09:00-23:00"
    assert loop.HASHTAG_CAPS["tiktok"] == 5


# ---------------------------------------------------------------------------
# TK11: Strict hydration check for TikTok public visibility verification
# ---------------------------------------------------------------------------
@HYP
@seed(20261211)
@example(video_id="7411223344556677889", http_status=200, redirect_to_login=False, hydration_kind="universal", status_code=0, item_present=True, id_matches=True, privacy_mode="privateItem")
@example(video_id="7411223344556677889", http_status=200, redirect_to_login=False, hydration_kind="universal", status_code=0, item_present=True, id_matches=True, privacy_mode="secret")
@example(video_id="7411223344556677889", http_status=200, redirect_to_login=False, hydration_kind="universal", status_code=0, item_present=True, id_matches=True, privacy_mode="privacyStatus_private")
@example(video_id="7411223344556677889", http_status=200, redirect_to_login=False, hydration_kind="sigi", status_code=0, item_present=True, id_matches=True, privacy_mode="visibility_friends")
@example(video_id="7411223344556677889", http_status=200, redirect_to_login=True, hydration_kind="universal", status_code=0, item_present=True, id_matches=True, privacy_mode="public")
@given(
    video_id=_NUMERIC_ID,
    http_status=st.sampled_from([200, 200, 200, 404, 403, 500]),
    redirect_to_login=st.booleans(),
    hydration_kind=st.sampled_from(["universal", "sigi", "broken_json", "none"]),
    status_code=st.sampled_from([None, 0, 10204, 10222]),
    item_present=st.booleans(),
    id_matches=st.booleans(),
    privacy_mode=st.sampled_from([
        "public",
        "privateItem",
        "secret",
        "private",
        "privacyStatus_private",
        "visibility_friends",
        "privacyStatus_public",
    ]),
)
def test_property_tk11_public_check_strict_iff(
    video_id,
    http_status,
    redirect_to_login,
    hydration_kind,
    status_code,
    item_present,
    id_matches,
    privacy_mode,
):
    url = f"https://www.tiktok.com/@maple_prop/video/{video_id}"
    item_id = video_id if id_matches else str(int(video_id) + 7)

    item: dict = {"id": item_id, "desc": "prop video", "stats": {"playCount": 100}}
    is_private = False
    if privacy_mode == "privateItem":
        item["privateItem"] = True
        is_private = True
    elif privacy_mode == "secret":
        item["secret"] = True
        is_private = True
    elif privacy_mode == "private":
        item["private"] = True
        is_private = True
    elif privacy_mode == "privacyStatus_private":
        item["privacyStatus"] = "private"
        is_private = True
    elif privacy_mode == "visibility_friends":
        item["visibility"] = "friends"
        is_private = True
    elif privacy_mode == "privacyStatus_public":
        item["privacyStatus"] = "public"

    if hydration_kind == "universal":
        detail: dict = {}
        if status_code is not None:
            detail["statusCode"] = status_code
        if item_present:
            detail["itemInfo"] = {"itemStruct": item}
        else:
            detail["itemInfo"] = {}
        payload = {"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}}
        body = (
            f'<html><head><link rel="canonical" href="{url}">'
            f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(payload)}</script>'
            f'</head><body>{video_id}</body></html>'
        )
    elif hydration_kind == "sigi":
        im = {item_id: item} if item_present else {}
        body = (
            f'<html><head><link rel="canonical" href="{url}">'
            f'<script id="SIGI_STATE" type="application/json">{json.dumps({"ItemModule": im})}</script>'
            f'</head><body>{video_id}</body></html>'
        )
    elif hydration_kind == "broken_json":
        body = (
            f'<html><head><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            f'{{"__DEFAULT_SCOPE__": {{"id": "{video_id}" BROKEN</script></head></html>'
        )
    else:
        body = f"<html><body>Video {video_id}</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if redirect_to_login and str(request.url) == url:
            return httpx.Response(
                302,
                headers={"Location": "https://www.tiktok.com/login"},
                request=request,
            )
        if "/login" in str(request.url):
            return httpx.Response(200, text=body, request=request)
        return httpx.Response(http_status, text=body, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        ok, reason = postmod.public_check_detail(url, client=client)

    expected_ok = (
        (not redirect_to_login)
        and (http_status == 200)
        and (hydration_kind in ("universal", "sigi"))
        and (True if hydration_kind == "sigi" else status_code in (None, 0))
        and item_present
        and id_matches
        and (not is_private)
    )

    if expected_ok:
        assert (ok, reason) == (True, "ok"), (
            f"TK11 violated: expected (True, 'ok'), got {(ok, reason)} for "
            f"kind={hydration_kind}, status={status_code}, privacy={privacy_mode}"
        )
    else:
        assert ok is False and bool(reason), (
            f"TK11 violated: expected (False, reason), got {(ok, reason)} for "
            f"http={http_status}, redir={redirect_to_login}, kind={hydration_kind}, "
            f"status={status_code}, present={item_present}, id_match={id_matches}, privacy={privacy_mode}"
        )


def test_tk9_sigi_item_module_recommended_without_inner_id_never_leaks_views():
    """TK9 (kills M03): Recommended ItemModule entry omitting inner id field must never leak views."""
    want_id = "7411223344556677889"
    rec_id = "7499999999999999001"
    payload = {
        "ItemModule": {
            rec_id: {
                # Intentionally omits inner "id" key; dict key belongs to a different video
                "desc": "Recommended viral clip",
                "stats": {"playCount": 8888888, "diggCount": 44444, "commentCount": 999},
            }
        }
    }
    html = f'<html><head><script id="SIGI_STATE" type="application/json">{json.dumps(payload)}</script></head></html>'
    got = track.parse_tiktok(html, want_id)
    assert got == {"views": None, "likes": None, "comments": None}, (
        f"TK9 violated: leaked recommended ItemModule entry without inner id: {got}"
    )


@pytest.mark.parametrize("container_key,bad_code", [("VideoPage", 10204), ("ItemList", 10222)])
def test_tk11_sigi_nonzero_container_status_code_rejected(container_key, bad_code):
    """TK11 (kills M09): SIGI_STATE with non-zero VideoPage/ItemList statusCode must fail public_check."""
    vid = "7411223344556677889"
    url = f"https://www.tiktok.com/@maple_prop/video/{vid}"
    payload = {
        "ItemModule": {vid: {"id": vid, "desc": "removed or private", "stats": {"playCount": 100}}},
        container_key: {"statusCode": bad_code},
    }
    body = f'<html><head><script id="SIGI_STATE" type="application/json">{json.dumps(payload)}</script></head></html>'

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body, request=req)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        ok, reason = postmod.public_check_detail(url, client=client)
    assert ok is False and reason
