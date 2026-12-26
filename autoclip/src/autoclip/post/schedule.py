"""Posting schedule of a new account (docs/INVARIANTS.md, PS1 to PS3). Pure functions, no I/O.

Day 1 is the account's `schedule_start` date: days 1 to 3 two warm-ups, days 4 and 5 one warm-up and one paid post,
day 6 onward paid posts only. This module says what is due; pacing.py still decides when (PS4).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

WARMUP, PAID = "warmup", "paid"


def phase(start: date, day: date) -> str:
    """"none" before `start`, "warmup" on days 1 to 3, "mixed" on days 4 and 5, "paid" from day 6 on."""
    n = (day - start).days
    if n < 0:
        return "none"
    if n <= 2:
        return "warmup"
    return "mixed" if n <= 4 else "paid"


def day_targets(start: date, day: date, paid_per_day: int = 2) -> dict[str, int]:
    """How many warm-up and paid posts `day` may have, at most."""
    if paid_per_day not in (1, 2):
        raise ValueError(f"paid_per_day must be 1 or 2, got {paid_per_day!r}")
    warmup, paid = {"none": (0, 0), "warmup": (2, 0), "mixed": (1, 1), "paid": (0, paid_per_day)}[phase(start, day)]
    return {WARMUP: warmup, PAID: paid}


def next_kind(start: date, day: date, done_today: Sequence[str], paid_per_day: int = 2) -> str | None:
    """The kind of the next post of `day` given the kinds already posted that day; None when the day is complete."""
    targets = day_targets(start, day, paid_per_day)
    done = list(done_today)
    for kind in done:
        if kind not in (WARMUP, PAID):
            raise ValueError(f"unknown post kind {kind!r}")
    return next((k for k in (WARMUP, PAID) if done.count(k) < targets[k]), None)
