"""Specification tests for RULE RD1 (TikTok Studio upload-page identity).

Written from RULE RD1, docs/INVARIANTS.md (TK3, RD1), and public signatures only.
Runs against a real headless Chromium page at https://www.tiktok.com/tiktokstudio/upload
with all requests intercepted locally (zero network traffic).
"""
from __future__ import annotations

import html
import json
import tempfile
from urllib.parse import urlparse

import pytest
from hypothesis import HealthCheck, Phase, assume, example, given, seed, settings
from hypothesis import strategies as st

from autoclip import signin
from autoclip.post import tiktok as tk
from realbrowser import real_patchright

UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"
FAKE_HOST = "www.tiktok.com"

HYP = settings(
    max_examples=15,
    deadline=None,
    derandomize=True,
    database=None,
    phases=[Phase.explicit, Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_HANDLE_CHARS = st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789._")
_VALID_HANDLE = (
    st.text(_HANDLE_CHARS, min_size=2, max_size=22)
    .filter(
        lambda s: any(c.isalpha() for c in s)
        and not s.startswith(".")
        and not s.endswith(".")
        and ".." not in s
        and s not in {"login", "upload", "signup", "explore", "foryou", "following", "tiktokstudio"}
    )
)
_UID_19 = st.integers(min_value=10**18, max_value=10**19 - 1).map(str)

_ADVERSARIAL_PIECES = st.sampled_from([
    "clip studio",
    '"quoted"',
    "O'Reilly",
    "rock & roll",
    "&quot;literal_entity&quot;",
    "&amp;double_amp",
    "<tag attr=\"x\">",
    "</script>",
    "a < b & c > d",
    "🔥🎬✨😀",
    '"uniqueId":"someoneelse"',
    '"uniqueId": "decoy_handle", "uid": "9999999999999999999"',
    '{"commonAppContext":{"user":{"uniqueId":"fake_nested","uid":"8888888888888888888"}}}',
    "backslash \\ path \\\"quote\\\"",
    "line1\nline2",
])
_ADVERSARIAL_TEXT = st.lists(_ADVERSARIAL_PIECES, min_size=0, max_size=4).map(" ".join)


@pytest.fixture(scope="module", autouse=True)
def guards():
    """Allow real local headless Chromium while all page routes remain strictly local."""
    return None


class _StudioUploadHarness:
    """Serves local HTML at https://www.tiktok.com/tiktokstudio/upload in real Chromium."""

    def __init__(self, ctx, page):
        self.ctx = ctx
        self.page = page
        self._html = "<!doctype html><html><body></body></html>"
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != FAKE_HOST:
            route.abort()
            return
        if u.path.startswith("/tiktokstudio/upload"):
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=self._html,
            )
            return
        route.abort()

    def load(self, page_html: str):
        self._html = page_html
        self.page.goto(UPLOAD_URL, wait_until="domcontentloaded")
        return self.page


@pytest.fixture(scope="module")
def studio(guards):
    real = real_patchright()["sync_api"]
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=profile, channel="chrome", headless=True
            )
        except Exception:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=profile, headless=True
            )
        try:
            ctx.add_cookies([
                {
                    "name": "sessionid",
                    "value": "tt_rd1_sess_token",
                    "domain": ".tiktok.com",
                    "path": "/",
                },
                {
                    "name": "sid_tt",
                    "value": "tt_rd1_sid_token",
                    "domain": ".tiktok.com",
                    "path": "/",
                },
            ])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            yield _StudioUploadHarness(ctx, page)
        finally:
            ctx.close()


def _escape_creator_json(raw_json: str, *, escape_single_quote: bool = True) -> str:
    if escape_single_quote:
        return html.escape(raw_json, quote=True)
    return (
        raw_json.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _creator_center_script(payload: object, *, escape_single_quote: bool = True) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    escaped = _escape_creator_json(raw, escape_single_quote=escape_single_quote)
    return f'<script id="__Creator_Center_Context__" type="application/json">{escaped}</script>'


def _universal_script(user_handle: str, uid: str | None = None) -> str:
    user: dict[str, object] = {"uniqueId": user_handle}
    if uid is not None:
        user["uid"] = uid
    payload = {"__DEFAULT_SCOPE__": {"webapp.app-context": {"user": user}}}
    return f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'


def _upload_shell(*scripts: str) -> str:
    joined = "\n".join(s for s in scripts if s)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<title>TikTok Studio</title>"
        f"{joined}"
        "</head><body><main><div id=\"upload-root\">Upload video</div></main></body></html>"
    )


@HYP
@seed(202612281)
@example(
    handle="studio_maple.99",
    uid="7123456789012345678",
    nickname='Clip & "Studio" <1> 🎬',
    bio='follow "uniqueId":"someoneelse" & <tag> "uid":"1111111111111111111" </script> 🔥',
    mixed_case=False,
    escape_single_quote=True,
)
@example(
    handle="creator_amp_test",
    uid="7987654321098765432",
    nickname="O'Reilly &quot;Boss&quot;",
    bio='&amp; "uniqueId":"other_creator" <a href="/@fake">x</a>',
    mixed_case=True,
    escape_single_quote=False,
)
@given(
    handle=_VALID_HANDLE,
    uid=_UID_19,
    nickname=_ADVERSARIAL_TEXT,
    bio=_ADVERSARIAL_TEXT,
    mixed_case=st.booleans(),
    escape_single_quote=st.booleans(),
)
def test_rd1_creator_center_context_reads_handle_uid_and_signin(
    studio, handle, uid, nickname, bio, mixed_case, escape_single_quote
):
    """RD1: HTML-escaped __Creator_Center_Context__ alone yields handle, uid, and signed_in."""
    raw_handle = handle.upper() if mixed_case else handle
    expected_handle = handle.lower()
    payload = {
        "commonAppContext": {
            "user": {
                "uniqueId": raw_handle,
                "uid": uid,
                "secUid": "MS4wLjABAAAA_rd1_test_secuid_0001",
                "nickName": nickname,
                "signature": bio,
                "verified": False,
                "region": "US",
            },
            "language": "en",
        }
    }
    page = studio.load(_upload_shell(_creator_center_script(payload, escape_single_quote=escape_single_quote)))

    assert tk.read_signed_in_handle(page) == expected_handle
    assert tk.read_signed_in_user_id(page) == uid

    outcome, info = signin.inspect_signin_page("tiktok", studio.ctx, page)
    assert outcome == "signed_in", f"expected signed_in, got {(outcome, info)!r}"
    assert info.get("handle") == expected_handle
    assert info.get("platform_user_id") == uid


@HYP
@seed(202612282)
@given(
    h_creator=_VALID_HANDLE,
    h_other=_VALID_HANDLE,
    uid=_UID_19,
    agree=st.booleans(),
    case_variant=st.booleans(),
)
def test_rd1_creator_center_and_universal_conflict_or_agreement(
    studio, h_creator, h_other, uid, agree, case_variant
):
    """RD1: Conflicting handles between __Creator_Center_Context__ and __UNIVERSAL_DATA_FOR_REHYDRATION__
    return None; agreeing handles return that handle."""
    if agree:
        h_univ = h_creator.upper() if case_variant else h_creator
    else:
        assume(h_creator.lower() != h_other.lower())
        h_univ = h_other

    creator_payload = {
        "commonAppContext": {
            "user": {
                "uniqueId": h_creator,
                "uid": uid,
                "secUid": "MS4wLjABAAAA_rd1_test_secuid_0002",
                "nickName": "Studio User",
                "signature": "",
            }
        }
    }
    page = studio.load(
        _upload_shell(
            _creator_center_script(creator_payload),
            _universal_script(h_univ, uid=uid if agree else None),
        )
    )

    got = tk.read_signed_in_handle(page)
    if agree:
        assert got == h_creator.lower()
    else:
        assert got is None


def test_rd1_signin_rejects_conflicting_creator_center_and_universal_handles(studio):
    """RD1: inspect_signin_page must not report signed_in when __Creator_Center_Context__
    and __UNIVERSAL_DATA_FOR_REHYDRATION__ disagree on the handle."""
    creator_payload = {
        "commonAppContext": {
            "user": {
                "uniqueId": "studio_alpha_acct",
                "uid": "7123456789012345678",
                "secUid": "MS4wLjABAAAA_rd1_conflict",
                "nickName": "Alpha",
                "signature": "",
            }
        }
    }
    page = studio.load(
        _upload_shell(
            _creator_center_script(creator_payload),
            _universal_script("main_beta_acct", uid="7999999999999999999"),
        )
    )
    assert tk.read_signed_in_handle(page) is None
    assert tk.read_signed_in_user_id(page) is None
    outcome, info = signin.inspect_signin_page("tiktok", studio.ctx, page)
    assert outcome != "signed_in", f"conflicting blocks must not sign in, got {(outcome, info)!r}"


@HYP
@seed(202612283)
@given(
    own_handle=_VALID_HANDLE,
    own_uid=_UID_19,
    decoy_video_author=_VALID_HANDLE,
    decoy_suggested=_VALID_HANDLE,
    decoy_top_user=_VALID_HANDLE,
    decoy_uid_1=_UID_19,
    decoy_uid_2=_UID_19,
    has_own_user=st.booleans(),
)
def test_rd1_uniqueid_elsewhere_in_block_never_returned(
    studio,
    own_handle,
    own_uid,
    decoy_video_author,
    decoy_suggested,
    decoy_top_user,
    decoy_uid_1,
    decoy_uid_2,
    has_own_user,
):
    """RD1: uniqueId/uid outside commonAppContext.user (video authors, suggested creators, etc.)
    are never returned and never pollute a valid signed-in user."""
    assume(len({own_handle.lower(), decoy_video_author.lower(), decoy_suggested.lower(), decoy_top_user.lower()}) == 4)
    assume(len({own_uid, decoy_uid_1, decoy_uid_2}) == 3)

    common_ctx: dict[str, object] = {
        "featuredCreator": {"uniqueId": decoy_suggested, "uid": decoy_uid_1},
    }
    if has_own_user:
        common_ctx["user"] = {
            "uniqueId": own_handle,
            "uid": own_uid,
            "secUid": "MS4wLjABAAAA_rd1_test_secuid_0003",
            "nickName": "Real Owner",
            "signature": f'shoutout to "uniqueId":"{decoy_video_author}"',
        }
    else:
        common_ctx["user"] = None

    payload = {
        "commonAppContext": common_ctx,
        "user": {"uniqueId": decoy_top_user, "uid": decoy_uid_2},
        "videoList": [
            {"id": "7400000000000000001", "author": {"uniqueId": decoy_video_author, "uid": decoy_uid_1}},
        ],
        "suggestedCreators": [
            {"user": {"uniqueId": decoy_suggested, "uid": decoy_uid_2}},
        ],
    }
    page = studio.load(_upload_shell(_creator_center_script(payload)))

    if has_own_user:
        assert tk.read_signed_in_handle(page) == own_handle.lower()
        assert tk.read_signed_in_user_id(page) == own_uid
    else:
        assert tk.read_signed_in_handle(page) is None
        assert tk.read_signed_in_user_id(page) is None


@pytest.mark.parametrize(
    "case_name,script_html",
    [
        ("no_block", ""),
        ("empty_script", '<script id="__Creator_Center_Context__" type="application/json"></script>'),
        (
            "broken_json",
            '<script id="__Creator_Center_Context__" type="application/json">'
            "&quot;commonAppContext&quot;:{&quot;user&quot;:{&quot;uniqueId&quot;:&quot;cut_off"
            "</script>",
        ),
        (
            "non_object_json_list",
            _creator_center_script(["not", "an", "object"]),
        ),
        (
            "non_object_json_null",
            _creator_center_script(None),
        ),
        (
            "missing_common_app_context",
            _creator_center_script({"otherKey": {"user": {"uniqueId": "wrong_place", "uid": "7111111111111111111"}}}),
        ),
        (
            "null_common_app_context",
            _creator_center_script({"commonAppContext": None}),
        ),
        (
            "missing_user",
            _creator_center_script({"commonAppContext": {"region": "US"}}),
        ),
        (
            "null_user",
            _creator_center_script({"commonAppContext": {"user": None}}),
        ),
        (
            "non_dict_user",
            _creator_center_script({"commonAppContext": {"user": "not_a_user_dict"}}),
        ),
        (
            "empty_user",
            _creator_center_script({"commonAppContext": {"user": {}}}),
        ),
        (
            "blank_uniqueid_and_uid",
            _creator_center_script({"commonAppContext": {"user": {"uniqueId": "", "uid": ""}}}),
        ),
        (
            "null_uniqueid_and_uid",
            _creator_center_script({"commonAppContext": {"user": {"uniqueId": None, "uid": None}}}),
        ),
    ],
)
def test_rd1_missing_null_broken_or_absent_returns_none_never_raises(studio, case_name, script_html):
    """RD1: Missing user, null user, broken JSON, or no block returns None and never raises."""
    page = studio.load(_upload_shell(script_html))
    assert tk.read_signed_in_handle(page) is None, case_name
    assert tk.read_signed_in_user_id(page) is None, case_name
    outcome, _info = signin.inspect_signin_page("tiktok", studio.ctx, page)
    assert outcome != "signed_in", case_name
