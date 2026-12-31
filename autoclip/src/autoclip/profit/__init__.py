"""The campaign profit engine (docs/PROFIT.md, rules PR1 to PR12): which campaign should the next clips go to?

model.py    what one more clip is worth on each campaign: pure maths, standard library only
choose.py   test a few clips, keep what works, drop the rest: pure
market.py   what the public campaign pages say about terms, budget and other people's clips
store.py    the bot's database on one side, the two pure parts on the other

The loop calls `update` after every tracking round and `order` when it picks work. With the engine off, cold, stale or
failing, `order` gives None and the loop does what it did before.
"""

from __future__ import annotations

from .choose import PROFILES
from .store import OFF_KEY, PROFILE_KEY, enabled, order, profile, scores, setting, update

__all__ = ["OFF_KEY", "PROFILES", "PROFILE_KEY", "enabled", "order", "profile", "scores", "setting", "update"]
