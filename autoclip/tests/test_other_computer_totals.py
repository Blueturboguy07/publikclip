"""Property and example tests for UX603 (autoclip.other_computer totals filtering and leak isolation)."""
from __future__ import annotations

import json
import math
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import config, other_computer

EARNINGS_NUM_KEYS = ("paid_usd", "est_usd", "views", "views_with_warmups", "posts", "tracked")
MONEY_NUM_KEYS = (
    "approved_net_usd",
    "approved_posts",
    "approved_posts_read",
    "pending_net_usd",
    "pending_posts",
    "pending_posts_read",
)
EARNINGS_ALL_KEYS = set(EARNINGS_NUM_KEYS) | {"last_tracked"}
MONEY_ALL_KEYS = set(MONEY_NUM_KEYS) | {"synced_at"}

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


def _status_for_raw(raw_status: dict) -> dict:
    """Run the real public folder-source status flow on raw_status."""
    with tempfile.TemporaryDirectory(prefix="ctp-oc-") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()
        src_dir = root / "remote"
        src_dir.mkdir()
        (src_dir / "status.json").write_text(
            json.dumps(raw_status, allow_nan=True),
            encoding="utf-8",
        )
        cfg = config.load(home)
        res = other_computer.verb_other_computer_set(
            cfg,
            kind="folder",
            name="Studio PC",
            path=str(src_dir),
            now=NOW,
        )
        assert res["ok"] is True
        return other_computer.verb_other_computer_status(cfg, refresh=True, now=NOW)


def _is_valid_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0


def _is_valid_iso(val) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    try:
        datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


_MIXED_NUM_VALUES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-500, max_value=500_000),
    st.floats(min_value=-100.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    st.sampled_from([float("nan"), float("inf"), float("-inf")]),
    st.text(max_size=12),
    st.lists(st.integers(0, 5), max_size=2),
    st.dictionaries(st.text(min_size=1, max_size=5), st.integers(0, 5), max_size=2),
)

_MIXED_TIME_VALUES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=0, max_value=2_000_000_000),
    st.sampled_from([
        "2026-12-28T10:15:00Z",
        "2026-12-28T09:30:00+00:00",
        "2026-12-28T08:00:00-05:00",
        "not-a-timestamp",
        "2026-13-45T99:99:99Z",
        "",
        "   ",
    ]),
)

_EXTRA_KEYS = st.dictionaries(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=14).filter(
        lambda k: k not in EARNINGS_ALL_KEYS and k not in MONEY_ALL_KEYS
    ),
    st.one_of(st.text(max_size=20), st.integers(-10, 10), st.booleans(), st.none()),
    max_size=4,
)

_EARNINGS_DOC = st.fixed_dictionaries(
    {k: _MIXED_NUM_VALUES for k in EARNINGS_NUM_KEYS},
    optional={"last_tracked": _MIXED_TIME_VALUES},
).flatmap(lambda d: _EXTRA_KEYS.map(lambda extra: {**d, **extra}))

_MONEY_DOC = st.fixed_dictionaries(
    {k: _MIXED_NUM_VALUES for k in MONEY_NUM_KEYS},
    optional={"synced_at": _MIXED_TIME_VALUES},
).flatmap(lambda d: _EXTRA_KEYS.map(lambda extra: {**d, **extra}))


@seed(20261228)
@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    earnings=st.one_of(st.none(), _EARNINGS_DOC, st.text(max_size=8), st.integers(-5, 5)),
    money=st.one_of(st.none(), _MONEY_DOC, st.lists(st.integers(0, 3), max_size=2)),
    extra_top=st.dictionaries(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=14).filter(
            lambda k: k not in {"earnings", "money", "time", "accounts", "posts"}
        ),
        st.one_of(st.text(max_size=16), st.integers(-10, 10), st.dictionaries(st.text(min_size=1, max_size=4), st.text(max_size=6), max_size=2)),
        max_size=4,
    ),
)
def test_ux603_other_computer_totals_filters_known_numbers_and_times_without_leaks(earnings, money, extra_top):
    """UX603 (Python): totals contains only finite non-negative non-bool numbers and valid ISO read times;
    invalid values become None; absent totals give None; no other raw status fields leak through."""
    raw = {"time": "2026-12-28T11:55:00Z", "accounts": [], "posts": [], **extra_top}
    if earnings is not None:
        raw["earnings"] = earnings
    if money is not None:
        raw["money"] = money

    ans = _status_for_raw(raw)
    assert ans["ok"] is True
    assert ans["configured"] is True

    totals = ans["totals"]
    has_e = isinstance(earnings, dict)
    has_m = isinstance(money, dict)

    if not has_e and not has_m:
        assert totals is None
        return

    assert isinstance(totals, dict)
    expected_sections = ({"earnings"} if has_e else set()) | ({"money"} if has_m else set())
    assert set(totals.keys()) == expected_sections

    if has_e:
        out_e = totals["earnings"]
        assert set(out_e.keys()) == EARNINGS_ALL_KEYS
        for k in EARNINGS_NUM_KEYS:
            v = earnings.get(k)
            if _is_valid_number(v):
                assert out_e[k] == v and type(out_e[k]) is not bool
            else:
                assert out_e[k] is None
        when = earnings.get("last_tracked")
        assert out_e["last_tracked"] == (when if _is_valid_iso(when) else None)

    if has_m:
        out_m = totals["money"]
        assert set(out_m.keys()) == MONEY_ALL_KEYS
        for k in MONEY_NUM_KEYS:
            v = money.get(k)
            if _is_valid_number(v):
                assert out_m[k] == v and type(out_m[k]) is not bool
            else:
                assert out_m[k] is None
        when = money.get("synced_at")
        assert out_m["synced_at"] == (when if _is_valid_iso(when) else None)


def test_ux603_other_computer_totals_real_example_and_missing_cases(tmp_path: Path):
    """Real example (101825 views, 144 posts, 143 tracked, 1.17 paid), unconfigured, and no-totals raw status."""
    # Unconfigured source gives totals: None.
    cfg = config.load(tmp_path / "unconfigured")
    unconf = other_computer.verb_other_computer_status(cfg, refresh=False, now=NOW)
    assert unconf["ok"] is True
    assert unconf["configured"] is False
    assert unconf["totals"] is None

    # Configured source with no earnings/money in raw status gives totals: None.
    no_totals = _status_for_raw({
        "time": "2026-12-28T11:50:00Z",
        "accounts": [],
        "posts": [],
        "secret_cookie": "never-leak-this",
        "totals": {"earnings": {"views": 999999}},
    })
    assert no_totals["totals"] is None

    # Configured source with real example numbers plus hostile values and extra keys.
    real = _status_for_raw({
        "time": "2026-12-28T11:55:00Z",
        "accounts": [],
        "posts": [],
        "auth_token": "top-secret",
        "earnings": {
            "views": 101825,
            "views_with_warmups": 102000,
            "posts": 144,
            "tracked": 143,
            "paid_usd": 1.17,
            "est_usd": True,  # bool must become None
            "last_tracked": "2026-12-28T11:30:00Z",
            "leaked_email": "owner@example.invalid",
        },
        "money": {
            "approved_net_usd": -5.0,  # negative must become None
            "approved_posts": float("inf"),  # non-finite must become None
            "approved_posts_read": float("nan"),  # NaN must become None
            "pending_net_usd": 4.25,
            "pending_posts": 12,
            "pending_posts_read": False,  # bool must become None
            "synced_at": "invalid-date",
            "raw_cookie": "secret",
        },
    })
    assert real["totals"] == {
        "earnings": {
            "paid_usd": 1.17,
            "est_usd": None,
            "views": 101825,
            "views_with_warmups": 102000,
            "posts": 144,
            "tracked": 143,
            "last_tracked": "2026-12-28T11:30:00Z",
        },
        "money": {
            "approved_net_usd": None,
            "approved_posts": None,
            "approved_posts_read": None,
            "pending_net_usd": 4.25,
            "pending_posts": 12,
            "pending_posts_read": None,
            "synced_at": None,
        },
    }
