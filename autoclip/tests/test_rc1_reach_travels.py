"""RC1 (reach travels): `app other-computer-status` returns a `reach` for every account of the other computer.

Written from the rule text and the public contract only: the source is the other computer's status.json in a
folder, set up with `other-computer-set` and read with the bridge verb `other-computer-status`.
"""
from __future__ import annotations

import json
import math
from itertools import count

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge
from abkit import run_bridge

SEED = 20261230
STATES = ("likely_shadowbanned", "low", "ok", "unknown")
KEYS = {"state", "median", "sampled", "views", "reason", "suggestions"}
ABSENT = object()
_serial = count(1)

FULL = {"state": "low", "median": 41.5, "sampled": 7, "views": [3, 0, 120, 41.5], "reason": "views are low",
        "suggestions": [{"code": "slow_down", "text": "Post less often."},
                        {"code": "new_hook", "text": "Try another first line."}]}


def number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def tip(v) -> bool:
    return isinstance(v, dict) and all(isinstance(v.get(k), str) and v[k] for k in ("code", "text"))


def subsequence(part: list, whole: list) -> bool:
    rest = iter(whole)
    return all(any(x == y for y in rest) for x in part)


@pytest.fixture
def world(make_env, tmp_path):
    env = make_env()

    def rows(reaches: list, *, cli: bool = False) -> list[dict]:
        """One other-computer account per entry of `reaches` (ABSENT: the field is not written)."""
        folder = tmp_path / f"other{next(_serial)}"
        folder.mkdir()
        accounts = []
        for i, reach in enumerate(reaches):
            a = {"account": f"rem{i}", "platform": "instagram", "handle": f"remote.{i}", "active": True,
                 "posting": True, "posts_today": 2, "views": 900 + i, "state": "ready"}
            if reach is not ABSENT:
                a["reach"] = reach
            accounts.append(a)
        (folder / "status.json").write_text(
            json.dumps({"time": "2026-12-30T12:00:00+00:00", "accounts": accounts, "posts": []}), encoding="utf-8")
        made = appbridge.dispatch(env.cfg, ["other-computer-set", "--kind", "folder", "--name", "PC",
                                            "--path", str(folder)])
        assert made["ok"] is True, made
        if cli:
            _, answer = run_bridge(env.home, "other-computer-status", "--refresh")
        else:
            answer = appbridge.dispatch(env.cfg, ["other-computer-status", "--refresh"])
        assert answer["ok"] is True, answer
        json.dumps(answer, allow_nan=False)  # the app reads strict JSON
        assert [r["handle"] for r in answer["accounts"]] == [f"remote.{i}" for i in range(len(reaches))]
        return answer["accounts"]

    return rows


def check(raw, got) -> None:
    if not (isinstance(raw, dict) and isinstance(raw.get("state"), str) and raw["state"] in STATES):
        assert got is None, (raw, got)
        return
    assert isinstance(got, dict), (raw, got)
    assert set(got) <= KEYS, got
    assert got["state"] == raw["state"]

    m = raw.get("median")
    assert got["median"] == m and number(got["median"]) if number(m) else got["median"] is None, (m, got["median"])
    s = raw.get("sampled")
    assert got["sampled"] == s and number(got["sampled"]) if number(s) else got["sampled"] in (None, 0), (s, got)
    assert got["sampled"] is None or not isinstance(got["sampled"], bool)

    views = raw.get("views")
    numbers = [v for v in views if number(v)] if isinstance(views, list) else []
    assert all(number(v) for v in got["views"] or []), got["views"]
    assert len(got["views"] or []) == min(50, len(numbers)), (views, got["views"])
    assert subsequence(got["views"] or [], numbers), (views, got["views"])

    if isinstance(raw.get("reason"), str):
        assert got["reason"] == raw["reason"]

    tips = raw.get("suggestions")
    tips = tips if isinstance(tips, list) else []
    good = [{"code": t["code"], "text": t["text"]} for t in tips if tip(t)]
    out = got["suggestions"] or []
    assert len(out) <= 6, out
    assert all(set(t) == {"code", "text"} for t in out), out
    assert subsequence(out, good), (tips, out)
    if len(good) == len(tips):
        assert len(out) == min(6, len(good)), (tips, out)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("cli", [False, True], ids=["dispatch", "command line"])
def test_RC1_a_judged_account_keeps_its_reach(world, state, cli):
    raw = {**FULL, "state": state}
    (row,) = world([raw], cli=cli)
    assert row["reach"] == raw


@pytest.mark.parametrize("raw", [
    ABSENT, None, [], [FULL], "low", 3, True, {}, {"state": None}, {"state": "banned"}, {"state": "OK"},
    {"state": " ok"}, {"state": ["ok"]}, {"state": {}}, {"state": 1}, {**FULL, "state": "shadowbanned"},
], ids=["missing", "null", "empty list", "list", "string", "number", "true", "empty object", "null state",
        "other word", "upper case", "padded", "list state", "object state", "number state", "near word"])
def test_RC1_anything_else_is_null(world, raw):
    (row,) = world([raw])
    assert "reach" in row and row["reach"] is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -1, -0.5, True, False, "7", None, [7]],
                         ids=["nan", "inf", "-inf", "-1", "-0.5", "true", "false", "text", "null", "list"])
def test_RC1_only_numbers_are_numbers(world, bad):
    raw = {**FULL, "median": bad, "sampled": bad, "views": [5, bad, 0]}
    (row,) = world([raw])
    check(raw, row["reach"])
    assert row["reach"]["views"] == [5, 0]


def test_RC1_views_stop_at_50_and_suggestions_at_6(world):
    raw = {**FULL, "views": list(range(80)), "suggestions": [{"code": f"c{i}", "text": f"t{i}"} for i in range(11)]}
    (row,) = world([raw])
    check(raw, row["reach"])
    assert len(row["reach"]["views"]) == 50 and len(row["reach"]["suggestions"]) == 6


def test_RC1_a_tip_without_a_code_or_a_text_is_left_out(world):
    good = {"code": "slow_down", "text": "Post less often."}
    raw = {**FULL, "suggestions": [good, {"code": "no_text"}, {"text": "no code"}, {"code": "", "text": "empty code"},
                                   {"code": "empty_text", "text": ""}, "junk"]}
    (row,) = world([raw])
    assert row["reach"]["suggestions"] == [good]


def _text(length: int) -> str:
    """Text whose every prefix is different, so a cut from the wrong end or in the middle shows."""
    return "".join(f"{i}." for i in range(length))[:length]


@pytest.mark.parametrize("extra", [-1, 0, 1, 200], ids=["under the bound", "at the bound", "one over", "far over"])
@pytest.mark.parametrize("where,bound", [("reason", 300), ("text", 300), ("code", 40)])
def test_RC1_SB6_text_is_cut_only_past_its_bound(world, where, bound, extra):
    sent = _text(bound + extra)
    one = {"code": "slow_down", "text": "Post less often."}
    raw = {**FULL, "suggestions": [one]}
    if where == "reason":
        raw["reason"] = sent
    else:
        raw["suggestions"] = [{**one, where: sent}]
    (row,) = world([raw])
    assert row["reach"] == {**raw, **({"reason": sent[:bound]} if where == "reason" else
                                      {"suggestions": [{**one, where: sent[:bound]}]})}


@pytest.mark.parametrize("extra", [-1, 0, 1], ids=["under the bound", "at the bound", "one over"])
def test_RC1_SB6_at_most_6_suggestions_and_50_views(world, extra):
    raw = {**FULL, "views": list(range(100, 100 + 50 + extra)),
           "suggestions": [{"code": f"c{i}", "text": f"t{i}"} for i in range(6 + extra)]}
    (row,) = world([raw])
    assert row["reach"]["suggestions"] == raw["suggestions"][:6]
    # The rule says how many views are kept, not which ones once there are too many.
    assert len(row["reach"]["views"]) == min(50, len(raw["views"]))
    assert subsequence(row["reach"]["views"], raw["views"])


@pytest.mark.parametrize("raw", [None, "junk", FULL, {**FULL, "median": float("nan"), "views": "no"},
                                 {"state": "ok", "posting": False, "handle": "x", "views": [1], "posts_today": 99}],
                         ids=["null", "junk", "full", "broken numbers", "names of row fields"])
def test_RC1_reach_changes_no_other_field(world, raw):
    (without,) = world([ABSENT])
    (with_it,) = world([raw])
    assert {k: v for k, v in with_it.items() if k != "reach"} == {k: v for k, v in without.items() if k != "reach"}


_NUMBER = st.one_of(st.integers(0, 10**9), st.floats(0, 1e9, allow_nan=False))
_JUNK = st.one_of(st.none(), st.booleans(), st.integers(-10**6, -1), st.floats(max_value=-0.001),
                  st.sampled_from([float("nan"), float("inf"), float("-inf")]), st.text(max_size=5),
                  st.lists(st.integers(0, 9), max_size=2), st.just({}))
_VALUE = st.one_of(_NUMBER, _JUNK)
_WORD = st.text(min_size=1, max_size=12).filter(lambda s: s.isprintable())
_TIP = st.fixed_dictionaries({"code": _WORD, "text": _WORD}, optional={"extra": st.integers()})
_BAD_TIP = st.one_of(_JUNK, st.fixed_dictionaries({"code": _WORD}), st.fixed_dictionaries({"text": _WORD}))
_REACH = st.one_of(
    st.just(ABSENT), _JUNK, st.lists(st.just(FULL), max_size=2),
    st.fixed_dictionaries(
        {"state": st.sampled_from([*STATES, *STATES, *STATES, "banned", "", None])},
        optional={"median": _VALUE, "sampled": st.one_of(st.integers(0, 10**6), _JUNK),
                  "views": st.one_of(st.lists(_VALUE, max_size=80), st.lists(_NUMBER, min_size=45, max_size=70), _JUNK),
                  "reason": _WORD,
                  "suggestions": st.one_of(st.lists(_TIP, max_size=10), st.lists(st.one_of(_TIP, _BAD_TIP),
                                                                                max_size=10), _JUNK),
                  "handle": _WORD}),
)


def test_RC1_property_any_status_file(world):
    @seed(SEED)
    @settings(max_examples=150, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(st.lists(_REACH, min_size=1, max_size=4))
    def run(reaches):
        plain = world([ABSENT] * len(reaches))
        for raw, row, base in zip(reaches, world(reaches), plain):
            check(None if raw is ABSENT else raw, row["reach"])
            assert {k: v for k, v in row.items() if k != "reach"} == {k: v for k, v in base.items() if k != "reach"}

    run()
