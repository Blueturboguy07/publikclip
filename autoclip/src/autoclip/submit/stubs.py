"""Vyro and Clipster submission stubs. Intentionally not implemented in v1: the owner joins and submits by hand.

Both would go through the owner's logged-in marketplace profile with the same rules as contentrewards.py.
Vyro terms ban scraping, so Vyro must also stay at human pace (SPEC section 1). The stubs return
Submission(status="needs_owner_join"): no row is written, nothing raises, the loop logs it and moves on, and the
post stays unsubmitted until the owner submits it by hand (or the 30 minute window expires it).

The 30 minute window guard runs first, exactly as in contentrewards.submit_post: a post past the window (or with no
posted_at) gets an `expired` row and a return value, never the NotImplementedError, so the loop stops retrying it.
"""

from __future__ import annotations

from typing import Any

from autoclip.types import Submission

from .window import expire_if_stale

NEEDS_OWNER_JOIN = "needs_owner_join"


def _needs_owner(post: Any, campaign: Any, source: str) -> Submission:
    return Submission(id="", post_id=str(post["id"]), campaign_id=campaign.id, status=NEEDS_OWNER_JOIN,
                      marketplace_ref=f"{source}: owner joins and submits by hand (submit stub)")


def submit_vyro(conn: Any, cfg: Any, *, post: Any, campaign: Any):
    expired = expire_if_stale(conn, post, campaign.id, source=getattr(campaign, "source", None) or "vyro")
    if expired is not None:
        return expired
    return _needs_owner(post, campaign, "vyro")


def submit_clipster(conn: Any, cfg: Any, *, post: Any, campaign: Any):
    expired = expire_if_stale(conn, post, campaign.id, source=getattr(campaign, "source", None) or "clipster")
    if expired is not None:
        return expired
    return _needs_owner(post, campaign, "clipster")
