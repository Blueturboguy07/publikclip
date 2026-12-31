"""Single table of marketplace payout pages, host allowlists, verified payout facts, and truthful rows (PO1 to PO8).

Minimums, fees, setup steps, site button wording, and the date each site was checked live in
PAYOUT_PAGES in one place. Sites not yet read on live signed-in pages keep `checked_on=None`
and `*_confirmed=False` and never invent minimums or fees.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import db
from .types import MARKETPLACE_ALIASES


@dataclass(frozen=True)
class PayoutPage:
    """One marketplace's payout page metadata, verified rules, and host security allowlist."""

    marketplace: str
    label: str
    url: str
    allowed_hosts: frozenset[str]
    profile_key: str
    min_payout_usd: float | None = None
    button_label: str | None = None
    history_url: str | None = None
    settings_url: str | None = None
    cadence_note: str | None = None
    fee_note: str | None = None
    setup_note: str | None = None
    timing_note: str | None = None
    checked_on: str | None = None
    url_confirmed: bool = False
    min_confirmed: bool = False
    button_confirmed: bool = False
    sync_supported: bool = False
    sync_reason: str | None = None
    bot_browser_allowed: bool = True
    notes: str = ""


PAYOUT_SITES: tuple[str, ...] = (
    "clipster",
    "vyro",
    "promotefun",
    "tryshoot",
    "clipping",
    "contentrewards",
)

ALIASES: dict[str, str] = dict(MARKETPLACE_ALIASES)

# Single source of truth for signed-in payout page addresses, allowed hosts, minimums, fees,
# setup steps, exact site button wording, and check dates.
PAYOUT_PAGES: dict[str, PayoutPage] = {
    "clipster": PayoutPage(
        marketplace="clipster",
        label="Clipster",
        url="https://www.clipster.com/earnings",
        allowed_hosts=frozenset({"www.clipster.com", "clipster.com"}),
        profile_key="clipster",
        min_payout_usd=50.0,
        button_label="Withdraw",
        cadence_note=None,
        fee_note="5% fee",
        setup_note=(
            "No setup in advance; enter payout details at each withdrawal. "
            "PayPal, Visa prepaid card, or Amazon gift card (each up to $2,000), USDT (ERC20), "
            "or bank transfer for Europe, UK, India, Indonesia, Nepal, Pakistan, and Philippines (not US banks)."
        ),
        timing_note="Money arrives about 2 days after a campaign ends and is reviewed. Withdraw appears only with a balance.",
        checked_on="2026-12-28",
        url_confirmed=True,
        min_confirmed=True,
        button_confirmed=True,
        sync_supported=True,
        notes="Checked live on signed-in Clipster /earnings on 2026-12-28.",
    ),
    "vyro": PayoutPage(
        marketplace="vyro",
        label="Vyro",
        url="https://app.vyro.com/earnings",
        allowed_hosts=frozenset({"app.vyro.com", "vyro.com"}),
        profile_key="vyro",
        min_payout_usd=10.0,
        button_label="Cash Out",
        settings_url="https://app.vyro.com/settings",
        cadence_note="Once every 7 days",
        fee_note="No Vyro fee listed",
        setup_note=(
            "Once: click Add account on Earnings (or Connect a Whop account in Settings) to create a new Whop account "
            "with your Vyro email (existing Whop accounts cannot be linked), then complete identity check and add a bank or wallet inside Whop."
        ),
        timing_note="Pending money usually becomes available 7 to 10 days after the campaign ends.",
        checked_on="2026-12-28",
        url_confirmed=True,
        min_confirmed=True,
        button_confirmed=True,
        sync_supported=True,
        notes="Checked live on signed-in Vyro /earnings and /settings on 2026-12-28.",
    ),
    "clipping": PayoutPage(
        marketplace="clipping",
        label="CLIPPING",
        url="https://clipping.net/c/discover",
        allowed_hosts=frozenset({"clipping.net", "www.clipping.net", "app.clipping.net"}),
        profile_key="clipping",
        min_payout_usd=0.0,
        button_label=None,
        cadence_note="Cycle-based; sent automatically on approval",
        fee_note="Payment processor fees may apply",
        setup_note=(
            "Sign in with Discord in your normal browser (CLIPPING terms section 4 forbid automated tools or browsers). "
            "One clipper account only; multiple social accounts allowed. "
            "Save the campaign payout method (PayPal, USDT on Ethereum, or USDC on Ethereum) before submitting. "
            "No dollar minimum; a clip counts from 1,000 views and each campaign sets its own total view minimum."
        ),
        timing_note="Paid automatically in batches after the sponsor closes the cycle, runs an anti-bot review, and approves payouts.",
        checked_on="2026-12-29",
        url_confirmed=False,
        min_confirmed=True,
        button_confirmed=False,
        sync_supported=False,
        sync_reason="Sync is off for CLIPPING because its terms (section 4) forbid automated tools. Open CLIPPING in your normal browser to check payouts.",
        bot_browser_allowed=False,
        notes="Terms (section 4) and public payout docs checked on 2026-12-29; never open clipping.net in the bot browser.",
    ),
    "tryshoot": PayoutPage(
        marketplace="tryshoot",
        label="Try Shoot",
        url="https://tryshoot.com/payouts",
        allowed_hosts=frozenset({"tryshoot.com", "www.tryshoot.com"}),
        profile_key="tryshoot",
        min_payout_usd=10.0,
        button_label=None,
        cadence_note=None,
        fee_note="7% Shoot fee plus payout provider fee",
        setup_note=(
            "Google sign-in works, then set username and birthday. "
            "ID check (government ID and face match via Didit, 18+) required before first withdrawal. "
            "Payouts via Wise bank transfer or USDT (Ethereum). Email code confirmation on every withdrawal."
        ),
        timing_note="Approved clips clear through a 10-day pending hold before becoming ready to withdraw. Hand in the ready-to-paste post link within 30 minutes of posting.",
        checked_on="2026-12-29",
        url_confirmed=False,
        min_confirmed=True,
        button_confirmed=False,
        sync_supported=False,
        sync_reason="Sync is off for Try Shoot because its terms ban scraping, bypassing rate limits, and evading submission limits. Open Try Shoot to check payouts.",
        bot_browser_allowed=True,
        notes="Terms and sign-in flow checked on 2026-12-29; no signed-in page seen yet so marker, payout path, and button text remain unconfirmed.",
    ),
    "promotefun": PayoutPage(
        marketplace="promotefun",
        label="Promote.fun",
        url="https://www.promote.fun/payouts",
        allowed_hosts=frozenset({"www.promote.fun", "promote.fun"}),
        profile_key="promotefun",
        min_payout_usd=None,
        button_label=None,
        checked_on=None,
        url_confirmed=False,
        min_confirmed=False,
        button_confirmed=False,
        sync_supported=False,
        sync_reason="Sync is off for Promote.fun. Open Promote.fun to check payouts.",
        notes="Not read on live signed-in pages yet. Host confirmed in connect_market.py; path, minimum, fee, and button text unconfirmed.",
    ),
    "contentrewards": PayoutPage(
        marketplace="contentrewards",
        label="Content Rewards",
        url="https://contentrewards.com/c/finance",
        allowed_hosts=frozenset({"contentrewards.com", "www.contentrewards.com"}),
        profile_key="contentrewards",
        min_payout_usd=10.0,
        button_label="Withdraw",
        history_url="https://contentrewards.com/c/earnings",
        fee_note="10% creator fee already taken before balance; withdrawal fee depends on method",
        setup_note=(
            "Once: verify identity (click Continue) and add a bank account; both ask for a code by email. "
            "Earnings reach your balance by themselves; click Withdraw to cash out."
        ),
        timing_note="Earnings move to your balance automatically; history is at /c/earnings.",
        checked_on="2026-12-28",
        url_confirmed=True,
        min_confirmed=True,
        button_confirmed=True,
        sync_supported=True,
        notes="Checked live on signed-in Content Rewards /c/finance and /c/earnings on 2026-12-28. Stays claimable even when switched off for new clips.",
    ),
}


def canonical_site(marketplace: str) -> str:
    """Normalize a marketplace name or alias to its canonical key in PAYOUT_SITES."""
    key = str(marketplace or "").strip().lower()
    canon = ALIASES.get(key)
    if canon is None:
        raise ValueError(f"unknown payout marketplace: {marketplace!r}")
    return canon


def payout_page_for(marketplace: str) -> PayoutPage:
    """Return the PayoutPage record for a marketplace."""
    return PAYOUT_PAGES[canonical_site(marketplace)]


def validate_payout_url(marketplace: str, url: str | None = None) -> str:
    """Verify PO2: target URL uses https and its host is in the site's allowed_hosts."""
    page = payout_page_for(marketplace)
    target = page.url if url is None else str(url).strip()
    if not target:
        raise ValueError("payout url is empty")
    parsed = urlsplit(target)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"payout url must use https: {target!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("payout url must not include credentials")
    host = (parsed.hostname or "").lower()
    if not host or host not in page.allowed_hosts:
        raise ValueError(f"payout url host {host!r} is not allowed for {page.marketplace}")
    if parsed.port not in (None, 443):
        raise ValueError(f"payout url port {parsed.port!r} is not allowed")
    return target


LEGACY_PROFILE_KEYS: dict[str, str] = {"promotefun": "promote", "tryshoot": "shoot"}


def profile_dir_for(cfg: Any, marketplace: str) -> Path:
    """Return the persistent signed-in browser profile directory for this marketplace (SITE-1).

    A folder saved under a site's old name is used only while the canonical folder does not exist."""
    page = payout_page_for(marketplace)
    if page.marketplace == "contentrewards":
        p = (getattr(cfg, "settings", None) or {}).get("marketplace_profile_dir")
        if p:
            return Path(str(p)).expanduser()
    primary = cfg.profiles_dir / f"marketplace_{page.profile_key}"
    legacy_key = LEGACY_PROFILE_KEYS.get(page.marketplace)
    if legacy_key and not primary.exists():
        legacy = cfg.profiles_dir / f"marketplace_{legacy_key}"
        if legacy.exists():
            return legacy
    return primary


def _num_or_none(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str) and not v.strip():
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN
        return None
    return round(out, 2)


def _read_payout_meta(conn: sqlite3.Connection, site: str) -> dict[str, Any]:
    raw = db.kv_get(conn, f"{site}:payout_meta")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _read_connection_map(conn: sqlite3.Connection) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        rows = conn.execute("SELECT marketplace, status FROM marketplace_connections").fetchall()
    except sqlite3.Error:
        return out
    for r in rows:
        try:
            canon = canonical_site(str(r["marketplace"] or ""))
        except ValueError:
            continue
        out[canon] = str(r["status"] or "not_connected").strip().lower()
    return out


def _profile_exists(cfg: Any, site: str) -> bool:
    try:
        pdir = profile_dir_for(cfg, site)
        return pdir.is_dir() and any(pdir.iterdir())
    except OSError:
        return False


def _new_clips_enabled(cfg: Any, site: str) -> bool:
    if site == "contentrewards":
        return bool(getattr(cfg, "allow_contentrewards", False))
    if site in ("promotefun", "tryshoot", "clipping"):
        return False
    return True


def _earliest_waiting_date(conn: sqlite3.Connection, site: str) -> str | None:
    """Return the earliest known future or pending payout/campaign end date for unpaid approved submissions."""
    source_keys = {site}
    if site == "contentrewards":
        source_keys.add("content_rewards")
    elif site == "promotefun":
        source_keys.add("promote")
    elif site == "tryshoot":
        source_keys.add("shoot")
    elif site == "clipping":
        source_keys.add("clipping.net")
    placeholders = ",".join("?" for _ in source_keys)
    try:
        rows = conn.execute(
            f"""SELECT s.payout_complete_at, c.end_date
                FROM submissions s
                LEFT JOIN campaigns c ON c.id = s.campaign_id
                WHERE LOWER(COALESCE(c.source, '')) IN ({placeholders})
                  AND LOWER(COALESCE(s.cr_status, s.status, '')) IN ('approved', 'pending', 'submitted')
                  AND LOWER(COALESCE(s.payout_status, '')) NOT IN ('paid', 'completed', 'complete')""",
            tuple(source_keys),
        ).fetchall()
    except sqlite3.Error:
        return None
    dates: list[str] = []
    for r in rows:
        for col in ("payout_complete_at", "end_date"):
            val = str(r[col] or "").strip()
            if val:
                dates.append(val)
    return min(dates) if dates else None


def _shortfall_text(ready_usd: float, min_payout_usd: float) -> str:
    """Format below-minimum progress and missing amount, e.g. '$1.17 of $10.00 ($8.83 short)'."""
    missing = round(max(0.0, min_payout_usd - ready_usd), 2)
    return f"${ready_usd:.2f} of ${min_payout_usd:.2f} (${missing:.2f} short)"


def _requirement_text(
    ready_usd: float | None,
    min_payout_usd: float | None,
    meta: dict[str, Any],
) -> str | None:
    """Return short inline blocker next to amount.

    PO8: Never push an identity check on someone who cannot withdraw yet (below minimum or zero/unread).
    """
    below_min = (
        min_payout_usd is not None
        and min_payout_usd > 0
        and ready_usd is not None
        and ready_usd < min_payout_usd
    )
    if below_min:
        return _shortfall_text(ready_usd, min_payout_usd)

    # Only surface setup/identity blockers when balance is actually read and eligible to withdraw.
    eligible = (
        ready_usd is not None
        and ready_usd > 0
        and (min_payout_usd is None or ready_usd >= min_payout_usd)
    )
    if not eligible:
        return None

    explicit = str(meta.get("requirement") or "").strip()
    if explicit:
        return explicit
    if meta.get("identity_missing") is True or meta.get("kyc_verified") is False:
        return "Identity check needed"
    if meta.get("payout_method_missing") is True or meta.get("wallet_missing") is True or meta.get("payout_method_configured") is False:
        return "Add bank or wallet"
    return None


def is_claimable(
    ready_to_claim_usd: float | None,
    min_payout_usd: float | None,
    requirement: str | None,
) -> bool:
    """PO3 / PO4: Claim is primary only when confirmed read balance > 0, meets minimum, and has no blocker."""
    if ready_to_claim_usd is None or ready_to_claim_usd <= 0:
        return False
    if min_payout_usd is not None and ready_to_claim_usd < min_payout_usd:
        return False
    if requirement:
        return False
    return True


def build_payout_rows(
    conn: sqlite3.Connection,
    cfg: Any,
    by_mkt: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build truthful per-marketplace payout rows sorted by claimable money first (PO1 to PO8)."""
    conn_map = _read_connection_map(conn)
    by_mkt = by_mkt or {}
    rows: list[dict[str, Any]] = []

    for idx, site in enumerate(PAYOUT_SITES):
        page = PAYOUT_PAGES[site]
        validate_payout_url(site)
        mkt_stats = by_mkt.get(site) or {}
        meta = _read_payout_meta(conn, site)

        sync_key = "cr_sync:last_at" if site == "contentrewards" else f"sync_{site}:last_synced_at"
        last_synced_at = mkt_stats.get("last_synced_at") or db.kv_get(conn, sync_key) or meta.get("read_at")
        last_synced_at = str(last_synced_at).strip() if last_synced_at else None

        # PO5: Never read is None ("Not read yet"), never 0. Estimates are never claimable.
        bal_raw = db.kv_get(conn, f"{site}:wallet_balance_usd")
        ready_usd = _num_or_none(bal_raw)
        if ready_usd is None and site == "contentrewards":
            wt_raw = db.kv_get(conn, "cr_payment_totals")
            if wt_raw:
                try:
                    wt = json.loads(wt_raw)
                    if isinstance(wt, dict):
                        for key in ("available_usd", "withdrawable_usd", "wallet_balance_usd"):
                            val = _num_or_none(wt.get(key))
                            if val is not None:
                                ready_usd = val
                                break
                except (ValueError, TypeError):
                    pass
        if ready_usd is None:
            ready_usd = _num_or_none(meta.get("ready_to_claim_usd"))
        if ready_usd is not None and ready_usd < 0:
            ready_usd = 0.0

        read = bool(last_synced_at) or (ready_usd is not None)

        paid_out_usd: float | None = None
        if read:
            paid_out_usd = _num_or_none(mkt_stats.get("paid_usd"))
            if paid_out_usd is None:
                paid_out_usd = _num_or_none(meta.get("paid_out_usd"))
            if paid_out_usd is None:
                paid_out_usd = 0.0

        waiting_usd: float | None = None
        meta_waiting = _num_or_none(meta.get("pending_balance_usd"))
        if meta_waiting is None:
            meta_waiting = _num_or_none(meta.get("waiting_usd"))
        if meta_waiting is not None:
            waiting_usd = max(0.0, meta_waiting)
        elif read:
            accrued_net = _num_or_none(mkt_stats.get("accrued_net_usd")) or 0.0
            paid_val = paid_out_usd or 0.0
            ready_val = ready_usd or 0.0
            waiting_usd = round(max(0.0, accrued_net - paid_val - ready_val), 2)

        min_payout_usd = _num_or_none(meta.get("min_payout_usd"))
        if min_payout_usd is None:
            min_payout_usd = page.min_payout_usd

        shortfall_usd: float | None = None
        if min_payout_usd is not None and ready_usd is not None and ready_usd < min_payout_usd:
            shortfall_usd = round(min_payout_usd - ready_usd, 2)

        requirement = _requirement_text(ready_usd, min_payout_usd, meta)
        can_claim = is_claimable(ready_usd, min_payout_usd, requirement)

        # Waiting reason and optional date
        waiting_reason: str | None = str(meta.get("waiting_reason") or "").strip().lower() or None
        waiting_until: str | None = str(meta.get("waiting_until") or "").strip() or None
        pending_count = int(mkt_stats.get("pending") or 0)
        approved_count = int(mkt_stats.get("approved") or 0)
        paid_count = int(mkt_stats.get("paid") or 0)
        total_subs = int(mkt_stats.get("total") or 0)

        if waiting_until is None and ((waiting_usd or 0) > 0 or approved_count > paid_count):
            waiting_until = _earliest_waiting_date(conn, site)

        if waiting_reason not in ("review", "minimum", "campaign_end"):
            if min_payout_usd is not None and ready_usd is not None and 0 < ready_usd < min_payout_usd:
                waiting_reason = "minimum"
            elif pending_count > 0:
                waiting_reason = "review"
            elif (waiting_usd or 0) > 0:
                waiting_reason = "campaign_end" if waiting_until else "review"
            else:
                waiting_reason = None

        conn_status = conn_map.get(site, "not_connected")
        has_signin = conn_status in ("connected", "unverified", "self_reported") or (
            site in ("promotefun", "tryshoot") and _profile_exists(cfg, site)
        )
        has_money = (
            (ready_usd is not None and ready_usd > 0)
            or (waiting_usd is not None and waiting_usd > 0)
            or (paid_out_usd is not None and paid_out_usd > 0)
            or total_subs > 0
        )

        rows.append(
            {
                "marketplace": site,
                "label": page.label,
                "payout_url": page.url,
                "history_url": page.history_url,
                "settings_url": page.settings_url,
                "allowed_hosts": sorted(page.allowed_hosts),
                "checked_on": page.checked_on,
                "url_confirmed": page.url_confirmed,
                "min_confirmed": page.min_confirmed,
                "button_confirmed": page.button_confirmed,
                "button_label": page.button_label,
                "sync_supported": page.sync_supported,
                "sync_reason": page.sync_reason,
                "bot_browser_allowed": page.bot_browser_allowed,
                "cadence_note": page.cadence_note,
                "fee_note": page.fee_note,
                "setup_note": page.setup_note,
                "timing_note": page.timing_note,
                "sync_supported": page.sync_supported,
                "has_signin": has_signin,
                "connection_status": conn_status,
                "new_clips_enabled": _new_clips_enabled(cfg, site),
                "read": read,
                "last_synced_at": last_synced_at,
                "ready_to_claim_usd": ready_usd,
                "shortfall_usd": shortfall_usd,
                "waiting_usd": waiting_usd,
                "waiting_reason": waiting_reason,
                "waiting_until": waiting_until,
                "paid_out_usd": paid_out_usd,
                "min_payout_usd": min_payout_usd,
                "requirement": requirement,
                "can_claim": can_claim,
                "visible": bool(has_signin or has_money),
                "_order": idx,
            }
        )

    rows.sort(
        key=lambda r: (
            0 if r["can_claim"] else 1,
            -(r["ready_to_claim_usd"] if r["ready_to_claim_usd"] is not None else -1.0),
            -(r["waiting_usd"] if r["waiting_usd"] is not None else -1.0),
            -(r["paid_out_usd"] if r["paid_out_usd"] is not None else -1.0),
            r["_order"],
        )
    )
    for r in rows:
        r.pop("_order", None)
    return rows


def claimable_total_usd(rows: list[dict[str, Any]]) -> float | None:
    """Sum ready_to_claim_usd across all claimable sites. None if no site has been read."""
    if not any(r.get("read") for r in rows):
        return None
    total = sum(
        float(r["ready_to_claim_usd"])
        for r in rows
        if r.get("can_claim") and isinstance(r.get("ready_to_claim_usd"), (int, float))
    )
    return round(total, 2)
