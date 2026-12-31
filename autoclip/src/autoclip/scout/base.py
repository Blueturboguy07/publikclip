"""Adapter interface and per-run context for the scout stage."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from ..config import log_event
from ..types import Campaign
from .http import PoliteClient
from .scoring import Priors


class Adapter(Protocol):
    name: str

    def fetch(self, ctx: "ScoutContext") -> list[Campaign]: ...


@dataclass
class ScoutContext:
    conn: sqlite3.Connection | None
    cfg: Any
    priors: Priors
    client: PoliteClient
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    scorer: Callable[[Campaign], Campaign] | None = None
    known_ids: set[str] = field(default_factory=set)
    status_done: set[str] = field(default_factory=set)  # joined campaigns whose status page was read this run

    @property
    def now_iso(self) -> str:
        return self.now.isoformat(timespec="seconds")

    def prelim_score(self, c: Campaign) -> float:
        """Ungated-score proxy used to pick which campaigns deserve a detail page."""
        if self.scorer is None:
            return 1.0
        s = self.scorer(c)
        if s.score > 0:
            return s.score
        # gated on a card-level fact only: skip it; otherwise rank by ungated score
        return 0.0

    def fresh_details(self) -> dict[str, Campaign]:
        """Campaigns already stored with detail data fetched within the TTL."""
        if self.conn is None:
            return {}
        out: dict[str, Campaign] = {}
        rows = self.conn.execute("SELECT json, fetched_at FROM campaigns WHERE source='contentrewards'").fetchall()
        for r in rows:
            try:
                c = Campaign.from_json(r["json"])
                at = datetime.fromisoformat(r["fetched_at"] or c.fetched_at or "")
            except Exception:
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            age_h = (self.now - at).total_seconds() / 3600.0
            if (c.score_factors.get("inputs") or {}).get("detail") and age_h < self.priors.detail_ttl_hours:
                out[c.id] = c
        return out


    def stored(self, source: str = "contentrewards") -> dict[str, Campaign]:
        """Every stored campaign of a source, fresh or not (id -> Campaign)."""
        if self.conn is None:
            return {}
        out: dict[str, Campaign] = {}
        for r in self.conn.execute("SELECT json FROM campaigns WHERE source=?", (source,)).fetchall():
            try:
                c = Campaign.from_json(r["json"])
            except Exception:
                continue
            out[c.id] = c
        return out


def log(ctx: ScoutContext, level: str, msg: str, **fields: Any) -> None:
    log_event(ctx.cfg, "scout", level, msg, **fields)
