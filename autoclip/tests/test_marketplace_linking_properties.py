"""Seeded Hypothesis property tests for marketplace account linking (rules LK1 to LK7).

One generated-input property test per rule named with its rule id, fixed seed (20261228).
Written strictly from autoclip/docs/INVARIANTS.md (LK1..LK7) and public signatures.
"""
from __future__ import annotations

import contextlib
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import appbridge, connections, db, loop
from autoclip.config import Account, Config
from autoclip.submit import clipster as submit_clipster
from autoclip.submit import sync_cr as submit_sync_cr
from autoclip.submit import vyro as submit_vyro
from conftest import make_campaign
from researchkit import LOGGED_IN, LOGIN_LINK, FakeContext, FakeOpener, FakePage, VirtualTime

HYP_SEED = 20261228
HYP_SETTINGS = dict(
    derandomize=True,
    deadline=None,
    database=None,
    max_examples=20,
    suppress_health_check=[
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
    ],
)

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()
PRIOR_ISO = "2026-12-26T09:30:00+00:00"
EXPECTED_ORDER = ["clipster", "vyro", "clipping", "tryshoot", "contentrewards"]
LINK_SUPPORTED_MARKETS = ["clipster", "vyro", "contentrewards"]
EXPECTED_ROW_KEYS = frozenset({
    "name",
    "new_clips",
    "mode",
    "manual_reason",
    "terms_note",
    "sync_supported",
    "sync_reason",
    "bot_browser_allowed",
    "link_supported",
    "accounts_checked_at",
    "accounts",
})
STATE_RANK = {"reconnect": 0, "not_linked": 1, "unknown": 2, "linked": 3}
PAID_PLATFORMS = ("instagram", "youtube", "tiktok")
LOGGED_IN_BY_MARKET = {
    "clipster": {"url": "https://www.clipster.com/discover", "present": ("button#profile-menu-button",), "texts": {}, "title": "Clipster"},
    "vyro": {"url": "https://app.vyro.com/", "present": ("a[href=\"/campaigns/add-clips\"]",), "texts": {}, "title": "Vyro"},
    "contentrewards": LOGGED_IN,
}
SIGNED_OUT_BY_MARKET = {
    "clipster": {"url": "https://www.clipster.com/discover", "present": ("button#header-sign-in-button",), "texts": {}, "title": "Clipster"},
    "vyro": {"url": "https://app.vyro.com/login", "present": ("a[href=\"/login\"]",), "texts": {"h1": ["Log in"]}, "title": "Log in"},
    "contentrewards": LOGIN_LINK,
}
OTHER_PLATFORMS = ("twitter", "snapchat", "facebook", "linkedin")

handle_st = st.from_regex(r"[a-z][a-z0-9_.]{1,14}", fullmatch=True)
decorated_handle_st = st.tuples(
    st.sampled_from(["", " ", "  "]),
    st.sampled_from(["", "@", "@@"]),
    handle_st,
    st.sampled_from(["", " ", "  "]),
).map(lambda t: f"{t[0]}{t[1]}{t[2]}{t[3]}")


def _make_cfg(home: Path, accounts: list[Account]) -> Config:
    cfg = Config(home=home, data_dir=home / "data", accounts=accounts, settings={})
    cfg.ensure_dirs()
    return cfg


def _norm_handle(raw: str) -> str:
    return raw.strip().lstrip("@").strip()


class _FailClient:
    def __init__(self, status: int, body: Any, exc: bool = False) -> None:
        self._status = status
        self._body = body
        self._exc = exc

    def request_json(self, _m: str, _u: str, **_kw) -> tuple[int, Any]:
        if self._exc:
            raise RuntimeError("simulated transport error")
        return self._status, self._body

    def get(self, url: str, **_kw) -> tuple[int, Any]:
        return self.request_json("GET", url)


# ---------------------------------------------------------------------------
# LK1 property: row shape, handle stripping, valid states, zero DB creation
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(PAID_PLATFORMS),
            decorated_handle_st,
            st.booleans(),
        ),
        min_size=0,
        max_size=6,
    ),
)
def test_property_lk1_row_shape_and_readonly(specs):
    with tempfile.TemporaryDirectory(prefix="lk1_") as td:
        home = Path(td)
        accounts = [
            Account(
                id=f"acc_{i}",
                platform=plat,
                handle=raw_h,
                profile_dir=home / f"p{i}",
                active=act,
            )
            for i, (plat, raw_h, act) in enumerate(specs)
        ]
        cfg = _make_cfg(home, accounts)
        assert not (home / "state.db").exists()

        out = appbridge.verb_marketplaces_get(cfg)
        assert not (home / "state.db").exists(), "LK1: marketplaces-get must not create state.db"
        assert out["ok"] is True
        assert [m["name"] for m in out["marketplaces"]] == EXPECTED_ORDER
        for row in out["marketplaces"]:
            assert set(row.keys()) == EXPECTED_ROW_KEYS
            assert isinstance(row["new_clips"], bool)
            expected_sync = row["name"] in LINK_SUPPORTED_MARKETS
            assert row["link_supported"] is expected_sync
            assert row["sync_supported"] is expected_sync
            assert row["bot_browser_allowed"] is (row["name"] != "clipping")
            if expected_sync:
                assert row["sync_reason"] is None
            else:
                assert isinstance(row["sync_reason"], str) and row["sync_reason"].strip()
            assert row["accounts_checked_at"] is None
            for acct in row["accounts"]:
                assert set(acct.keys()) == {"id", "platform", "handle", "state"}
                assert not acct["handle"].startswith("@")
                assert acct["handle"] == acct["handle"].strip()
                assert acct["state"] in STATE_RANK


# ---------------------------------------------------------------------------
# LK2 property: active + paid-platform filtering and rank/index ordering
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(PAID_PLATFORMS + OTHER_PLATFORMS),
            handle_st,
            st.booleans(),
            st.sampled_from(["linked", "reconnect", "not_linked"]),
        ),
        min_size=1,
        max_size=8,
        unique_by=lambda x: (x[0], x[1]),
    ),
    vyro_read=st.booleans(),
)
def test_property_lk2_filtering_and_deterministic_order(specs, vyro_read):
    with tempfile.TemporaryDirectory(prefix="lk2_") as td:
        home = Path(td)
        accounts = [
            Account(
                id=f"a_{i}",
                platform=plat,
                handle=h,
                profile_dir=home / f"p{i}",
                active=act,
            )
            for i, (plat, h, act, _st) in enumerate(specs)
        ]
        cfg = _make_cfg(home, accounts)
        conn = db.connect(cfg)
        if vyro_read:
            linked_rows = [{"platform": p, "handle": h} for p, h, _a, st_v in specs if p in PAID_PLATFORMS and st_v == "linked"]
            recon_rows = [{"platform": p, "handle": h} for p, h, _a, st_v in specs if p in PAID_PLATFORMS and st_v == "reconnect"]
            db.kv_set(conn, "vyro:linked_accounts", json.dumps(linked_rows))
            db.kv_set(conn, "vyro:reconnect_accounts", json.dumps(recon_rows))
            db.kv_set(conn, "vyro:linked_accounts_at", NOW_ISO)
        conn.close()

        out = appbridge.verb_marketplaces_get(cfg)
        vyro_row = next(m for m in out["marketplaces"] if m["name"] == "vyro")

        expected_included = [
            (i, f"a_{i}", st_v if vyro_read else "unknown")
            for i, (plat, _h, act, st_v) in enumerate(specs)
            if act and plat in PAID_PLATFORMS
        ]
        expected_sorted = sorted(expected_included, key=lambda t: (STATE_RANK[t[2]], t[0]))
        got = [(a["id"], a["state"]) for a in vyro_row["accounts"]]
        assert got == [(aid, st_v) for _i, aid, st_v in expected_sorted]


# ---------------------------------------------------------------------------
# LK3 property: per-marketplace state resolution & platform isolation
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    shared_handle=handle_st,
    linked_plat=st.sampled_from(PAID_PLATFORMS),
    recon_plat=st.sampled_from(PAID_PLATFORMS),
    corrupted=st.sampled_from([None, "{bad", "{}", "null", "123"]),
)
def test_property_lk3_state_resolution_and_platform_isolation(shared_handle, linked_plat, recon_plat, corrupted):
    with tempfile.TemporaryDirectory(prefix="lk3_") as td:
        home = Path(td)
        accounts = [
            Account(id=f"acc_{p}", platform=p, handle=f"@{shared_handle}", profile_dir=home / p, active=True)
            for p in PAID_PLATFORMS
        ]
        cfg = _make_cfg(home, accounts)
        conn = db.connect(cfg)

        if corrupted is not None:
            db.kv_set(conn, "clipster:linked_accounts", corrupted)
            db.kv_set(conn, "vyro:linked_accounts", corrupted)
            db.kv_set(conn, "cr_social_accounts", corrupted)
            conn.close()
            out = appbridge.verb_marketplaces_get(cfg)
            for m in out["marketplaces"]:
                assert all(a["state"] == "unknown" for a in m["accounts"]), (
                    f"LK3: corrupted kv {corrupted!r} on {m['name']} must yield unknown only"
                )
            return

        # Distinct states for the same handle across platforms
        clip_items = [{"platform": linked_plat, "username": shared_handle, "oauth_connected": True}]
        vyro_linked = [{"platform": linked_plat, "handle": shared_handle}]
        vyro_recon = []
        cr_items = [{"platform": linked_plat, "username": shared_handle, "status": "active"}]
        if recon_plat != linked_plat:
            clip_items.append({"platform": recon_plat, "username": shared_handle, "status": "expired"})
            vyro_recon.append({"platform": recon_plat, "handle": shared_handle})
            cr_items.append({"platform": recon_plat, "username": shared_handle, "status": "expired"})

        assert submit_clipster._note_linked(conn, {"data": {"accounts": clip_items}}, now_iso=NOW_ISO) is True
        db.kv_set(conn, "vyro:linked_accounts", json.dumps(vyro_linked))
        db.kv_set(conn, "vyro:reconnect_accounts", json.dumps(vyro_recon))
        db.kv_set(conn, "vyro:linked_accounts_at", NOW_ISO)
        db.kv_set(conn, "cr_social_accounts", json.dumps(cr_items))
        db.kv_set(conn, "cr_social_accounts_at", NOW_ISO)
        conn.close()

        out = appbridge.verb_marketplaces_get(cfg)
        assert [m["name"] for m in out["marketplaces"]] == EXPECTED_ORDER
        for m in out["marketplaces"]:
            by_plat = {a["platform"]: a["state"] for a in m["accounts"]}
            if m["name"] not in LINK_SUPPORTED_MARKETS:
                assert m["link_supported"] is False
                for p in PAID_PLATFORMS:
                    assert by_plat[p] == "unknown", (m["name"], p, by_plat)
                continue
            for p in PAID_PLATFORMS:
                if p == linked_plat:
                    assert by_plat[p] == "linked", (m["name"], p, by_plat)
                elif p == recon_plat:
                    assert by_plat[p] == "reconnect", (m["name"], p, by_plat)
                else:
                    assert by_plat[p] == "not_linked", (m["name"], p, by_plat)


# ---------------------------------------------------------------------------
# LK4 property: failed reads preserve last known states and timestamps
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    handle=handle_st,
    plat=st.sampled_from(PAID_PLATFORMS),
    bad_status=st.sampled_from([401, 403, 429, 500, 502, 503]),
    bad_payload=st.sampled_from([None, "html error", {}, {"data": "not_list"}, {"data": {"accounts": "bad"}}, []]),
    raise_exc=st.booleans(),
)
def test_property_lk4_failed_reads_preserve_kv_and_timestamp(handle, plat, bad_status, bad_payload, raise_exc):
    with tempfile.TemporaryDirectory(prefix="lk4_") as td:
        home = Path(td)
        cfg = _make_cfg(home, [Account(id="a1", platform=plat, handle=handle, profile_dir=home / "p1", active=True)])
        conn = db.connect(cfg)
        camp = make_campaign(
            id="clipster-11111111-2222-4333-8444-555555555555",
            source="clipster",
            status="open",
            platforms=[plat],
            cpm_by_platform={plat: 2.0},
            ends_at="2027-01-30T00:00:00+00:00",
        )
        db.save_campaign(conn, camp, status="open")

        initial_kv = {
            "clipster:linked_accounts": json.dumps([{"platform": plat, "handle": handle, "state": "linked"}]),
            "clipster:linked_at": PRIOR_ISO,
            "vyro:linked_accounts": json.dumps([{"platform": plat, "handle": handle}]),
            "vyro:reconnect_accounts": json.dumps([]),
            "vyro:linked_accounts_at": PRIOR_ISO,
            "cr_social_accounts": json.dumps([{"platform": plat, "username": handle, "status": "active"}]),
            "cr_social_accounts_at": PRIOR_ISO,
        }
        for k, v in initial_kv.items():
            db.kv_set(conn, k, v)

        fail_client = _FailClient(bad_status if not raise_exc else 200, bad_payload, exc=raise_exc)
        assert submit_clipster.refresh_linked(conn, cfg, client=fail_client, now_iso=NOW_ISO) is False
        assert submit_vyro.refresh_linked(conn, cfg, client=fail_client, now_iso=NOW_ISO) is False

        def bad_cr_fetcher(*_a, **_k):
            if raise_exc:
                raise RuntimeError("cr boom")
            return {"authenticated": False, "socialAccounts": bad_payload}

        assert submit_sync_cr.refresh_linked(conn, cfg, fetcher=bad_cr_fetcher, now_iso=NOW_ISO) is False

        after_kv = {k: db.kv_get(conn, k) for k in initial_kv}
        assert after_kv == initial_kv
        conn.close()


# ---------------------------------------------------------------------------
# LK5 property: Vyro campaign_block_reason agrees with marketplaces-get
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    plat=st.sampled_from(PAID_PLATFORMS),
    handles=st.lists(handle_st, min_size=1, max_size=4, unique=True),
    vyro_mode=st.sampled_from(["unchecked", "none_linked", "reconnect_only", "one_linked"]),
)
def test_property_lk5_vyro_block_reason_agrees_with_marketplaces_get(plat, handles, vyro_mode):
    with tempfile.TemporaryDirectory(prefix="lk5_") as td:
        home = Path(td)
        accounts = [
            Account(id=f"a_{i}", platform=plat, handle=h, profile_dir=home / f"p{i}", active=True)
            for i, h in enumerate(handles)
        ]
        cfg = _make_cfg(home, accounts)
        conn = db.connect(cfg)
        camp = make_campaign(
            id="vyro-prop-camp",
            source="vyro",
            status="open",
            platforms=[plat],
            cpm_by_platform={plat: 2.0},
            ends_at="2027-01-30T00:00:00+00:00",
            source_footage_urls=["https://example.com/v.mp4"],
        )
        db.save_campaign(conn, camp, status="open")

        if vyro_mode == "none_linked":
            db.kv_set(conn, "vyro:linked_accounts", json.dumps([]))
            db.kv_set(conn, "vyro:linked_accounts_at", NOW_ISO)
        elif vyro_mode == "reconnect_only":
            db.kv_set(conn, "vyro:linked_accounts", json.dumps([]))
            db.kv_set(conn, "vyro:reconnect_accounts", json.dumps([{"platform": plat, "handle": handles[0]}]))
            db.kv_set(conn, "vyro:linked_accounts_at", NOW_ISO)
        elif vyro_mode == "one_linked":
            db.kv_set(conn, "vyro:linked_accounts", json.dumps([{"platform": plat, "handle": handles[-1]}]))
            db.kv_set(conn, "vyro:linked_accounts_at", NOW_ISO)

        reason = submit_vyro.campaign_block_reason(conn, camp, cfg=cfg)
        fits = loop.vyro_unlinked_fits(conn, cfg, now=NOW)
        mkt = next(m for m in appbridge.verb_marketplaces_get(cfg)["marketplaces"] if m["name"] == "vyro")
        states = {a["id"]: a["state"] for a in mkt["accounts"]}
        conn.close()

        if vyro_mode == "unchecked":
            assert all(s == "unknown" for s in states.values())
            assert reason == "vyro: linked accounts not checked yet"
            assert fits == []
        elif vyro_mode == "one_linked":
            assert any(s == "linked" for s in states.values())
            assert reason is None
            assert all(states[a.id] in {"not_linked", "reconnect"} for a, _c in fits)
        else:
            assert all(s in {"not_linked", "reconnect"} for s in states.values())
            assert reason is not None and reason.startswith("link ") and reason.endswith(" on Vyro")
            assert all(states[a.id] in {"not_linked", "reconnect"} for a, _c in fits)
            assert len(fits) == len(handles)


# ---------------------------------------------------------------------------
# LK6 property: accounts_page=True stays open when signed in, refreshes after close
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    marketplace=st.sampled_from(LINK_SUPPORTED_MARKETS),
    close_at=st.floats(min_value=6.0, max_value=24.0, allow_nan=False, allow_infinity=False),
    signed_in=st.booleans(),
)
def test_property_lk6_accounts_page_stays_open_and_refreshes_on_close(marketplace, close_at, signed_in):
    with tempfile.TemporaryDirectory(prefix="lk6_") as td:
        home = Path(td)
        cfg = _make_cfg(home, [Account(id="a1", platform="youtube", handle="prop_h", profile_dir=home / "p1", active=True)])
        conn = db.connect(cfg)
        vt = VirtualTime()
        events: list[str] = []
        page_spec = LOGGED_IN_BY_MARKET[marketplace] if signed_in else SIGNED_OUT_BY_MARKET[marketplace]
        # Signed-in stays open until closed_at; signed-out stays open until timeout_s (closed_at=None -> needs_login)
        effective_close = close_at if signed_in else None
        effective_timeout = 60.0 if signed_in else close_at

        class Opener:
            def __init__(self) -> None:
                self.visited: list[str] = []

            def __call__(self, _pdir, *_a, **_kw):
                page = FakePage(vt, [(0.0, page_spec)], closed_at=effective_close)

                @contextlib.contextmanager
                def cm():
                    events.append("open")
                    try:
                        yield FakeContext(page), page
                    finally:
                        self.visited.extend(page.visited)
                        events.append("close")

                return cm()

        op = Opener()
        row = connections.connect(
            conn,
            cfg,
            marketplace,
            timeout_s=effective_timeout,
            opener=op,
            sleep=vt.sleep,
            clock=vt.monotonic,
            accounts_page=True,
            accounts_reader=lambda _c, _cfg, m: (events.append(f"read:{m}") or True),
        )
        conn.close()

        assert op.visited and op.visited[0] == connections.ACCOUNT_URLS[marketplace]
        assert vt.total_slept >= close_at
        if signed_in:
            assert row.status in {"connected", "unverified"}
            assert events == ["open", "close", f"read:{marketplace}"]
        else:
            assert row.status == "needs_login"
            assert events == ["open", "close"]


# ---------------------------------------------------------------------------
# LK7 property: plain check & connect preserve AC-14 isolation (0 kv/event writes)
# ---------------------------------------------------------------------------


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    marketplace=st.sampled_from(LINK_SUPPORTED_MARKETS),
    sentinel_val=st.text(min_size=1, max_size=24),
    signed_in=st.booleans(),
)
def test_property_lk7_plain_check_and_connect_ac14_isolation(marketplace, sentinel_val, signed_in):
    with tempfile.TemporaryDirectory(prefix="lk7_") as td:
        home = Path(td)
        cfg = _make_cfg(home, [Account(id="a1", platform="youtube", handle="prop_h", profile_dir=home / "p1", active=True)])
        conn = db.connect(cfg)
        db.kv_set(conn, "ac14:sentinel", sentinel_val)

        before_kv = [tuple(r) for r in conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()]
        before_ev = [tuple(r) for r in conn.execute("SELECT * FROM account_events ORDER BY rowid").fetchall()]
        page_spec = LOGGED_IN_BY_MARKET[marketplace] if signed_in else SIGNED_OUT_BY_MARKET[marketplace]
        reader_hits: list[str] = []

        vt1 = VirtualTime()
        connections.check(
            conn, cfg, marketplace, opener=FakeOpener(vt1, page_spec),
            accounts_reader=lambda _c, _cfg, m: (reader_hits.append(m) or True),
        )
        vt2 = VirtualTime()
        connections.connect(
            conn, cfg, marketplace, timeout_s=9.0,
            opener=FakeOpener(vt2, page_spec, closed_at=6.0 if not signed_in else None),
            sleep=vt2.sleep, clock=vt2.monotonic,
            accounts_reader=lambda _c, _cfg, m: (reader_hits.append(m) or True),
        )

        after_kv = [tuple(r) for r in conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()]
        after_ev = [tuple(r) for r in conn.execute("SELECT * FROM account_events ORDER BY rowid").fetchall()]
        conn.close()

        assert after_kv == before_kv
        assert after_ev == before_ev
        assert reader_hits == []


# ---------------------------------------------------------------------------
# LK3 property (duplicate Clipster records): any connected record wins over
# broken/expired records in any arrival order; zero connected -> not linked
# ---------------------------------------------------------------------------


_CLIPSTER_CONNECTED_RECORDS = [
    {"oauth_connected": True},
    {"is_connected": True},
    {"connected": True},
    {"status": "active"},
    {},
]

_CLIPSTER_BROKEN_RECORDS = [
    {"oauth_connected": False},
    {"is_connected": False},
    {"connected": False},
    {"needs_reconnect": True},
    {"expired": True},
    {"token_expired": True},
    {"reconnect_required": True},
    {"status": "expired"},
    {"status": "disconnected"},
    {"status": "reconnect"},
    {"status": "needs_reconnect"},
    {"status": "token_expired"},
    {"status": "reauth_required"},
]


@seed(HYP_SEED)
@settings(**HYP_SETTINGS)
@given(
    plat=st.sampled_from(PAID_PLATFORMS),
    handle=handle_st,
    record_mix=st.lists(
        st.one_of(
            st.tuples(st.just(True), st.sampled_from(_CLIPSTER_CONNECTED_RECORDS)),
            st.tuples(st.just(False), st.sampled_from(_CLIPSTER_BROKEN_RECORDS)),
        ),
        min_size=0,
        max_size=7,
    ),
)
def test_property_lk3_clipster_duplicate_records_order_invariant(plat, handle, record_mix):
    with tempfile.TemporaryDirectory(prefix="lk3_dup_") as td:
        home = Path(td)
        cfg = _make_cfg(home, [Account(id="a_dup", platform=plat, handle=f"@{handle}", profile_dir=home / "p1", active=True)])
        conn = db.connect(cfg)

        has_connected = any(is_ok for is_ok, _extra in record_mix)
        records = [{"platform": plat, "username": f"@{handle}", **extra} for _is_ok, extra in record_mix]

        # Test both the generated order and its reverse to guarantee order-independence
        for ordered in (records, list(reversed(records))):
            assert submit_clipster._note_linked(conn, {"data": {"accounts": ordered}}, now_iso=NOW_ISO) is True
            direct_state = submit_clipster.account_link_state(conn, handle, plat)
            mkt = next(m for m in appbridge.verb_marketplaces_get(cfg)["marketplaces"] if m["name"] == "clipster")
            bridge_state = mkt["accounts"][0]["state"]
            assert direct_state == bridge_state

            if has_connected:
                assert bridge_state == "linked", f"connected record present in {ordered!r}, got {bridge_state!r}"
            else:
                assert bridge_state != "linked", f"no connected record in {ordered!r}, must not be linked"
                expected = "reconnect" if len(ordered) > 0 else "not_linked"
                assert bridge_state == expected, f"no connected record in {ordered!r}, expected {expected!r}, got {bridge_state!r}"

        conn.close()
