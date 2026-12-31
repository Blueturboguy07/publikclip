"""Reading the public page of a campaign: gaps found by mutation testing (ROUND-BEHAVIOURS.md statements 2, 8, 10, 11, 13).

Written from the behaviour statements and the public names only (campaignstatus: classify, read_public, use_client,
record, latest, age, is_fresh, is_stale, aware, Reading, UNKNOWN_REASON, PAUSED_REF). Nothing here reads a function
body under autoclip/src.

The campaign detail page. The statements say the page carries a "campaign detail payload" with a data status and a
visible "Status:" line, but the public names do not show how the payload is encoded in the page (a react-query
dehydrated state in the flight data, which the public contract does not describe and which could not be built from
the tests alone). Every positive page below therefore carries the payload as one JSON script element, and the
payload decoder of the scout adapter (`autoclip.scout.contentrewards.parse_detail`) is replaced by a stand-in that
reads that element. Everything else is the real code: the supplied client, the visible text reading, the
classification, the time stamp. The one test that needs "no payload" runs the real decoder on a page without any
payload. See the report: payload decoding itself is not covered by this file.

Statement 8 (shared client reuse and the 15 minute trip memory) cannot be tested from the public names: the client
factory and the clock it uses are private. Only the use_client rules are tested here.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from conftest import MIDDAY, make_campaign

try:
    from autoclip import campaignstatus as cs

    CS_ERROR = ""
except ImportError as exc:  # pragma: no cover
    cs = None  # type: ignore[assignment]
    CS_ERROR = f"campaignstatus missing: {exc}"

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module calls the real campaignstatus.read_public
NOW = MIDDAY
REAL_DECODER = {"test_s2_a_page_without_the_campaign_detail_payload_raises_and_stores_nothing"}  # run on the real decoder
MISSING = object()  # the data status is absent from the payload


def need() -> None:
    if cs is None:
        pytest.fail(CS_ERROR, pytrace=False)


@pytest.fixture(autouse=True)
def _seam(request):
    need()
    if request.node.name not in REAL_DECODER:
        request.getfixturevalue("decoder")


# ================================================================================================================
# the fake polite client and the fake detail page
# ================================================================================================================
def detail_page(campaign_id: str, data_status="active", status_line: str | None = "Accepting clips", *,
                lines_before: tuple[str, ...] = (), script_line: str | None = None, payload: bool = True) -> str:
    """The public detail page: visible text, a visible "Status: <line>" paragraph, and the detail payload."""
    visible = "".join(f"<p>{x}</p>" for x in lines_before)
    if status_line is not None:
        visible += f"<p>Status: {status_line}</p>"
    hidden = ""
    if script_line is not None:
        hidden += f'<script>var shown = "Status: {script_line}";</script><style>/* Status: {script_line} */</style>'
    data = ""
    if payload:
        camp: dict = {"id": campaign_id, "title": "Clip the Daily Podcast", "kind": "clipping"}
        if data_status is not MISSING:
            camp["status"] = data_status
        data = f'<script id="__detail" type="application/json">{json.dumps(camp)}</script>'
    return f"<html><head><title>Campaign</title></head><body><h1>Clip the Daily Podcast</h1>{visible}{hidden}{data}</body></html>"


_DETAIL_RE = re.compile(r'<script id="__detail" type="application/json">(.*?)</script>', re.S)


def stand_in_decoder(html: str):
    """Stands in for the scout adapter's payload decoder: the payload is the JSON of the __detail script element."""
    m = _DETAIL_RE.search(html)
    return json.loads(m.group(1)) if m else None


@pytest.fixture
def decoder(monkeypatch):
    from autoclip.scout import contentrewards as cr

    monkeypatch.setattr(cr, "parse_detail", stand_in_decoder)


class FakeClient:
    """The scout's polite client: get_text(url) returns the scripted page, every request is recorded."""

    def __init__(self, html: str | Exception | None = None, pages: dict | None = None) -> None:
        self.html, self.pages = html, pages or {}
        self.requested: list[str] = []
        self.request_count = 0
        self.tripped = None

    def get_text(self, url: str) -> str:
        self.requested.append(url)
        self.request_count += 1
        out = self.pages.get(url, self.html)
        if isinstance(out, BaseException):
            raise out
        if out is None:
            raise AssertionError(f"unscripted page {url}")
        return out

    def close(self) -> None:
        return None


def detail_url(cid: str) -> str:
    """The public detail page of a campaign (the same address pattern the submit tests use for the marketplace)."""
    return f"https://contentrewards.com/c/campaigns/{cid}"


def campaign(cid: str = "cr-1"):
    return make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}")


def read(html: str, cid: str = "cr-1"):
    client = FakeClient(html)
    with cs.use_client(client):
        reading = cs.read_public(campaign(cid))
    return reading, client


# ================================================================================================================
# statement 2: reading the public page through a supplied client (the real read_public)
# ================================================================================================================
def test_s2_data_active_and_status_accepting_is_an_accepting_reading_stamped_now():
    before = datetime.now(timezone.utc)
    reading, client = read(detail_page("cr-1", "active", "Accepting clips"))
    after = datetime.now(timezone.utc)
    assert reading.accepting is True and reading.reason == "accepting"
    assert reading.ts.tzinfo is not None and reading.ts.utcoffset() == timedelta(0)
    assert before - timedelta(seconds=5) <= reading.ts <= after + timedelta(seconds=5)
    assert client.request_count == 1


def test_s2_data_paused_with_an_accepting_visible_line_is_not_accepting_and_the_reason_names_paused():
    reading, _ = read(detail_page("cr-1", "paused", "Accepting clips"))
    assert reading.accepting is False
    assert "paused" in reading.reason.lower()


def test_s2_data_active_with_a_not_accepting_visible_line_is_not_accepting_and_the_reason_has_the_line():
    reading, _ = read(detail_page("cr-1", "active", "Not accepting new clips"))
    assert reading.accepting is False
    assert "Not accepting new clips" in reading.reason


def test_s2_data_active_and_no_visible_status_line_is_not_accepting_and_says_the_line_is_missing():
    with pytest.raises(ValueError, match="no readable intake status"):  # LI2: unreadable intake status is unknown intake
        read(detail_page("cr-1", "active", None))


@pytest.mark.parametrize("script_line", ["Accepting clips", "Accepting submissions"])
def test_s2_a_status_line_that_exists_only_inside_script_or_style_is_ignored(script_line):
    with pytest.raises(ValueError, match="no readable intake status"):  # LI2: script-only status line is ignored -> unknown intake
        read(detail_page("cr-1", "active", None, script_line=script_line))


def test_s2_a_script_line_does_not_replace_the_visible_line():
    reading, _ = read(detail_page("cr-1", "active", "Not accepting new clips", script_line="Accepting clips"))
    assert reading.accepting is False and "Not accepting new clips" in reading.reason


@pytest.mark.parametrize("bad", [3, 1.5, ["active"], {"a": "active"}, MISSING], ids=["int", "float", "list", "dict", "absent"])
def test_s2_a_data_status_that_is_not_a_string_is_missing_and_not_accepting(bad):
    with pytest.raises(ValueError, match="no readable intake status"):  # LI2: missing/non-string data status is unknown intake
        read(detail_page("cr-1", bad, "Accepting clips"))


def test_s2_a_page_without_the_campaign_detail_payload_raises_and_stores_nothing(make_env):
    env = make_env()
    html = detail_page("cr-1", "active", "Accepting clips", payload=False)
    client = FakeClient(html)
    with cs.use_client(client):
        with pytest.raises(Exception):
            cs.read_public(campaign("cr-1"))
    assert cs.latest(env.conn, "cr-1") is None
    stored = " ".join(str(tuple(r)) for r in env.conn.execute("SELECT * FROM kv").fetchall())
    assert "cr-1" not in stored


def test_s2_the_page_requested_is_the_detail_page_of_that_campaign():
    reading, client = read(detail_page("cr-77", "active", "Accepting clips"), cid="cr-77")
    assert reading.accepting is True
    assert len(client.requested) == 1
    assert client.requested == [detail_url("cr-77")]


def test_s2_two_campaigns_are_read_from_their_own_pages():
    client = FakeClient(pages={
        detail_url("cr-a"): detail_page("cr-a", "active", "Accepting clips"),
        detail_url("cr-b"): detail_page("cr-b", "paused", "Paused by the brand since Dec 15"),
    })
    with cs.use_client(client):
        a, b = cs.read_public(campaign("cr-a")), cs.read_public(campaign("cr-b"))
    assert a.accepting is True and b.accepting is False
    assert client.requested == [detail_url("cr-a"), detail_url("cr-b")]


def test_s2_a_client_error_is_raised_to_the_caller():
    client = FakeClient(OSError("connection reset by peer"))
    with cs.use_client(client):
        with pytest.raises(OSError):
            cs.read_public(campaign("cr-1"))


# ================================================================================================================
# statement 8: use_client
# ================================================================================================================
def test_s8_while_use_client_is_active_every_read_goes_through_it_and_no_other():
    first = FakeClient(detail_page("cr-1", "active", "Accepting clips"))
    with cs.use_client(first):
        for _ in range(3):
            assert cs.read_public(campaign("cr-1")).accepting is True
    assert first.request_count == 3


def test_s8_the_previous_client_is_back_when_the_block_ends_also_after_an_error_inside_it():
    outer = FakeClient(detail_page("cr-1", "active", "Accepting clips"))
    inner = FakeClient(detail_page("cr-1", "paused", "Paused by the brand since Dec 15"))
    with cs.use_client(outer):
        assert cs.read_public(campaign()).accepting is True
        with cs.use_client(inner):
            assert cs.read_public(campaign()).accepting is False
        assert cs.read_public(campaign()).accepting is True, "after a normal end the outer client is back"
        with pytest.raises(RuntimeError):
            with cs.use_client(inner):
                assert cs.read_public(campaign()).accepting is False
                raise RuntimeError("boom inside the block")
        assert cs.read_public(campaign()).accepting is True, "after an error inside the block the outer client is back"
    assert (outer.request_count, inner.request_count) == (3, 2)


def test_s8_a_later_block_uses_its_own_client_and_never_an_earlier_one():
    first = FakeClient(detail_page("cr-1", "active", "Accepting clips"))
    second = FakeClient(detail_page("cr-1", "paused", "Paused by the brand since Dec 15"))
    with cs.use_client(first):
        assert cs.read_public(campaign()).accepting is True
    with cs.use_client(second):
        assert cs.read_public(campaign()).accepting is False
    assert (first.request_count, second.request_count) == (1, 1)


# ================================================================================================================
# statement 10 and 13: the reason texts
# ================================================================================================================
def test_s10_paused_data_with_a_not_accepting_line_names_both():
    ok, reason = cs.classify("paused", "Not accepting submissions")
    assert ok is False
    assert "paused" in reason.lower() and "Not accepting submissions" in reason


def test_s10_a_missing_data_status_says_the_page_status_is_missing():
    ok, reason = cs.classify(None, "Accepting submissions")
    assert ok is False and "status" in reason.lower() and "missing" in reason.lower()


def test_s10_a_missing_line_says_the_status_line_is_missing():
    for line in (None, "", "   "):
        ok, reason = cs.classify("active", line)
        assert ok is False and "status line" in reason.lower() and "missing" in reason.lower(), (line, reason)


def test_s10_the_seam_constants():
    assert cs.UNKNOWN_REASON == "status unknown"
    assert cs.PAUSED_REF == "campaign paused: "


def _value(n: int, start: str = "") -> str:
    return start + "z" * (n - len(start))


@pytest.mark.parametrize("n, whole", [(79, True), (80, True), (81, False), (150, False)])
def test_s13_a_data_status_value_is_cut_to_80_characters_in_the_reason(n, whole):
    value = _value(n)
    ok, reason = cs.classify(value, "Accepting submissions")
    assert ok is False
    assert value[:80] in reason
    assert (value in reason) is whole
    assert len(reason) <= 200


@pytest.mark.parametrize("n, whole", [(79, True), (80, True), (81, False), (150, False)])
def test_s13_a_status_line_value_is_cut_to_80_characters_in_the_reason(n, whole):
    line = _value(n, "Not accepting ")
    ok, reason = cs.classify("active", line)
    assert ok is False
    assert line[:80] in reason
    assert (line in reason) is whole
    assert len(reason) <= 200


def test_s13_both_values_at_80_characters_fit_in_the_200_character_reason():
    data, line = _value(80), _value(80, "Not accepting ")
    ok, reason = cs.classify(data, line)
    assert ok is False and len(reason) <= 200 and data in reason


def test_s13_the_stored_reason_is_cut_to_200_characters(make_env):
    env = make_env()
    long = "".join(chr(97 + i % 26) for i in range(300))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=False, reason=long, ts=NOW))
    got = cs.latest(env.conn, "cr-1")
    assert got is not None and len(got.reason) == 200 and got.reason == long[:200]


def test_s13_a_reason_of_exactly_200_characters_is_kept_whole(make_env):
    env = make_env()
    exact = "q" * 200
    cs.record(env.conn, "cr-1", cs.Reading(accepting=False, reason=exact, ts=NOW))
    assert cs.latest(env.conn, "cr-1").reason == exact


def test_s13_a_reading_stored_with_an_empty_reason_comes_back_empty(make_env):
    env = make_env()
    cs.record(env.conn, "cr-1", cs.Reading(accepting=False, reason="", ts=NOW))
    got = cs.latest(env.conn, "cr-1")
    assert got is not None and got.accepting is False and got.reason == ""
    cs.record(env.conn, "cr-2", cs.Reading(accepting=True, reason="", ts=NOW))
    assert cs.latest(env.conn, "cr-2").reason == ""


def test_s13_the_warning_for_a_new_pause_carries_an_empty_reason_as_empty(make_env):
    env = make_env()
    flagged = cs.record(env.conn, "cr-1", cs.Reading(accepting=False, reason="", ts=NOW), env.cfg)
    assert flagged is True
    records = []
    for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
        records += [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    events = [r for r in records if r.get("msg") == "campaign paused" and r.get("level") == "warning"]
    assert len(events) == 1 and events[0].get("campaign_id") == "cr-1"
    assert events[0].get("reason") == ""


# ================================================================================================================
# statement 11: time handling and the return values of record
# ================================================================================================================
def test_s11_a_time_without_a_zone_is_utc():
    naive = datetime(2026, 12, 1, 12, 0, 0)
    got = cs.aware(naive)
    assert got.tzinfo is not None and got.utcoffset() == timedelta(0)
    assert got == datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_s11_a_time_with_a_zone_keeps_its_instant():
    plus2 = timezone(timedelta(hours=2))
    local = datetime(2026, 12, 1, 14, 0, 0, tzinfo=plus2)
    assert cs.aware(local) == datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    minus8 = timezone(timedelta(hours=-8))
    assert cs.aware(datetime(2026, 12, 1, 4, 0, tzinfo=minus8)) == datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def test_s11_the_age_of_a_reading_dated_in_the_future_is_exactly_zero():
    future = cs.Reading(accepting=True, reason="x", ts=NOW + timedelta(minutes=5))
    assert cs.age(future, NOW) == timedelta(0)
    assert cs.age(cs.Reading(accepting=True, reason="x", ts=NOW + timedelta(seconds=1)), NOW) == timedelta(0)


def test_s11_the_age_of_a_past_reading_is_the_difference():
    assert cs.age(cs.Reading(accepting=True, reason="x", ts=NOW - timedelta(minutes=17)), NOW) == timedelta(minutes=17)


@pytest.mark.parametrize("age_s, fresh, stale", [
    (0, True, False), (3599, True, False), (3600, True, False), (3601, False, False),
    (6 * 3600 - 1, False, False), (6 * 3600, False, True), (6 * 3600 + 1, False, True),
])
def test_s11_freshness_and_staleness_limits(age_s, fresh, stale):
    reading = cs.Reading(accepting=True, reason="x", ts=NOW - timedelta(seconds=age_s))
    assert cs.is_fresh(reading, NOW) is fresh
    assert cs.is_stale(reading, NOW) is stale


@settings(max_examples=60, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(age_s=st.sampled_from([0, 1, 59, 3599, 3600, 3601, 7200, 21599, 21600, 21601, 90000]),
       zone_h=st.sampled_from([-12, -8, -1, 0, 1, 2, 5, 9, 14]))
def test_s11_readings_with_a_zone_or_none_give_the_same_freshness_as_their_utc_equivalent(age_s, zone_h):
    utc_ts = NOW - timedelta(seconds=age_s)
    local = utc_ts.astimezone(timezone(timedelta(hours=zone_h)))
    naive_utc = utc_ts.replace(tzinfo=None)
    base = cs.Reading(accepting=True, reason="x", ts=utc_ts)
    for variant in (local, naive_utc):
        other = cs.Reading(accepting=True, reason="x", ts=variant)
        assert cs.is_fresh(other, NOW) is cs.is_fresh(base, NOW), (variant, age_s)
        assert cs.is_stale(other, NOW) is cs.is_stale(base, NOW), (variant, age_s)
        assert cs.age(other, NOW) == cs.age(base, NOW), (variant, age_s)


def test_s11_a_stored_reading_with_an_offset_time_is_the_same_moment(make_env):
    env = make_env()
    plus2 = timezone(timedelta(hours=2))
    local = (NOW - timedelta(minutes=30)).astimezone(plus2)
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=local))
    got = cs.latest(env.conn, "cr-1")
    assert cs.aware(got.ts) == NOW - timedelta(minutes=30)
    assert cs.is_fresh(got, NOW) is True


def test_s11_record_returns_false_for_accepting_true_for_a_new_pause_false_for_a_repeat(make_env):
    env = make_env()
    t = [NOW - timedelta(hours=10 - i) for i in range(10)]

    def rec(cid, accepting, i):
        return cs.record(env.conn, cid, cs.Reading(accepting=accepting, reason="r", ts=t[i]))

    assert rec("cr-1", True, 0) is False, "an accepting reading is never a new pause"
    assert rec("cr-1", False, 1) is True, "the first not accepting reading after an accepting one"
    assert rec("cr-1", False, 2) is False, "a repeated not accepting reading"
    assert rec("cr-1", False, 3) is False
    assert rec("cr-1", True, 4) is False
    assert rec("cr-1", False, 5) is True, "paused again after a reopening"
    assert rec("cr-2", False, 0) is True, "the first reading ever, not accepting, counts as new"
    assert rec("cr-2", False, 1) is False


def _kv(env) -> dict:
    return {r[0]: r[1] for r in env.conn.execute("SELECT key, value FROM kv").fetchall()}


def _flag_key(env, cid: str, text: str, when: datetime) -> str:
    from autoclip import db

    before = _kv(env)
    db.set_paused_flag(env.conn, cid, text, when)
    added = set(_kv(env)) - set(before)
    assert len(added) == 1, f"the join-time flag is one stored value: {added}"
    return next(iter(added))


def test_s11_a_newer_accepting_reading_removes_the_join_time_flag(make_env):
    env = make_env()
    key = _flag_key(env, "cr-1", "Paused by the brand", NOW - timedelta(hours=1))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=NOW - timedelta(minutes=10)))
    assert key not in _kv(env)


def test_s11_an_accepting_reading_older_than_the_flag_leaves_it(make_env):
    env = make_env()
    key = _flag_key(env, "cr-1", "Paused by the brand", NOW - timedelta(hours=1))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=NOW - timedelta(hours=3)))
    assert key in _kv(env)


def test_s11_a_not_accepting_reading_never_removes_the_flag(make_env):
    env = make_env()
    key = _flag_key(env, "cr-1", "Paused by the brand", NOW - timedelta(hours=1))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=False, reason="Paused", ts=NOW))
    assert key in _kv(env)


def test_s11_an_accepting_reading_exactly_at_the_flag_time_removes_it(make_env):
    env = make_env()
    key = _flag_key(env, "cr-1", "Paused by the brand", NOW - timedelta(hours=1))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=NOW - timedelta(hours=1)))
    assert key not in _kv(env)


@pytest.mark.parametrize("garbage", ["not json {{{", "", "null", "[1, 2]", "\x00\x01"])
def test_s11_a_corrupt_flag_is_removed_by_a_newer_accepting_reading_without_an_error(make_env, garbage):
    env = make_env()
    key = _flag_key(env, "cr-1", "Paused by the brand", NOW - timedelta(hours=1))
    env.conn.execute("UPDATE kv SET value=? WHERE key=?", (garbage, key))
    env.conn.commit()
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=NOW))
    assert key not in _kv(env)


def test_s11_a_flag_of_another_campaign_is_never_removed(make_env):
    env = make_env()
    key_other = _flag_key(env, "cr-other", "Paused by the brand", NOW - timedelta(hours=1))
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="Accepting", ts=NOW))
    assert key_other in _kv(env)
