"""Which campaign gets the next clips: test a few clips, keep what works, drop the rest (PR4 to PR8).

Pure functions on plain numbers. `value_of` turns what the model expects into one number for a profile, `arrange` puts
the campaigns in order for the NEXT job. The tournament in docs/PROFIT.md plays exactly this code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

DAY_SHARE = 0.5         # of a normal day's clips, one campaign that is still tested
TEST_CLIPS = 6          # clips a campaign gets before we decide
TEST_AHEAD = 18         # clips it may get while the views of the first ones are not in yet
WEEK_MAX = 30           # clips a week on one campaign: more of the same tires the viewers
FIRST_WINS = 8          # clips that paid before the "quick wins" profile turns into "max"

MAX, STEADY, BOLD, WINS = "max", "steady", "bold", "wins"
PROFILES = (MAX, STEADY, BOLD, WINS)

KEEP, TEST, WAIT, DROP = "keep", "test", "wait", "drop"


@dataclass(frozen=True)
class Row:
    """One campaign for `arrange`."""
    id: str
    value: float            # from value_of
    measured: float         # clips of ours whose views are known
    made: float             # clips of ours, also those not posted or not measured yet
    recent: float = 0.0     # clips made in the last 7 days
    today: float = 0.0      # clips made in the last 24 hours


def value_of(usd: float, p_paid: float, paid_usd: float, profile: str = MAX, wins: int = 0) -> float:
    """Expected dollars of one clip, bent by the taste for risk. usd = p_paid * paid_usd."""
    p = max(p_paid, 1e-6)
    if profile == STEADY:
        return usd * p ** 0.6
    if profile == BOLD:
        return usd * p ** -0.35
    if profile == WINS and wins < FIRST_WINS:
        return max(p_paid, 0.0) * min(paid_usd, 3.0)
    return usd


def states(rows: Iterable[Row], n: int = TEST_CLIPS, ahead: float = TEST_AHEAD) -> dict[str, str]:
    """keep: tested, and still better than the best campaign that is not tested. drop: tested, and worse. test: it
    still gets test clips. wait: all test clips are made, the views are not in yet."""
    rows = list(rows)
    fresh = [r.value for r in rows if r.measured < n]
    bar = max(fresh, default=0.0)
    out = {}
    for r in rows:
        if r.measured >= n:
            out[r.id] = KEEP if r.value > bar or not fresh else DROP
        else:
            out[r.id] = TEST if r.made < ahead else WAIT
    return out


def arrange(rows: Iterable[Row], n: int = TEST_CLIPS, ahead: float = TEST_AHEAD, day_cap: bool = True) -> list[tuple[str, str]]:
    """[(campaign, state)], the best place for the next job first.

    Half of the clips go to what works, half to tests: whichever side got less in the last 24 hours goes first. (Not the
    last 7 days: the test clips of a campaign that has just proved itself would count against it.) Then the
    campaigns that wait for views, then the dropped ones: they are never removed, only last."""
    rows = list(rows)
    st = states(rows, n, ahead)
    by: Mapping[str, list[Row]] = {s: sorted((r for r in rows if st[r.id] == s), key=lambda r: (-r.value, r.id))
                                   for s in (KEEP, TEST, WAIT, DROP)}
    total = sum(r.today for r in rows)

    day = DAY_SHARE * max(total, sum(r.recent for r in rows) / 7) if day_cap else float("inf")

    def side(s: str, cap: float) -> list[Row]:  # over a limit: after the others of its side, never out of it
        over = lambda r: r.recent >= WEEK_MAX or (r.today > 0 and r.today >= cap)
        return [r for r in by[s] if not over(r)] + [r for r in by[s] if over(r)]

    keep, test = side(KEEP, float("inf")), side(TEST, day)
    kept = sum(r.today for r in by[KEEP])
    a, b = (keep, test) if keep and 2 * kept <= total else (test, keep)
    order: list[Row] = []
    for i in range(max(len(a), len(b))):
        order += a[i:i + 1] + b[i:i + 1]
    order += by[WAIT] + by[DROP]
    return [(r.id, st[r.id]) for r in order]
