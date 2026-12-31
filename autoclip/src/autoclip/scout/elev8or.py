"""Elev8or adapter: stub. Returns [] until a logged-in browser reader exists.

TODO (browser lane): no public listing is parsed here; read campaigns through the
owner's logged-in browser profile at human pace once the owner has joined. Never type
credentials; on a login or challenge page record an account_event and stop.
"""

from __future__ import annotations

from ..types import Campaign
from .base import ScoutContext

SOURCE = "elev8or"


class Elev8orAdapter:
    name = SOURCE

    def fetch(self, ctx: ScoutContext) -> list[Campaign]:
        return []
