"""Pasted campaigns and local hand-in records."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from datetime import date, datetime, time, timezone
from urllib.parse import urlsplit, urlunsplit

from . import approval_policy, campaignlogo, compliance, db, fairrules, joinpolicy, rulelinks, vod
from .config import iso
from .types import Campaign

SOURCES = approval_policy.HAND_CAMPAIGN_HOSTS
PLATFORMS = ("youtube", "instagram", "tiktok")


def page_url(source, url):
    if not url or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in url):
        raise ValueError("Paste the HTTPS campaign link for this marketplace.")
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    if (parts.scheme != "https" or host != SOURCES.get(source)
            or parts.netloc.lower() not in {host, f"www.{host}"}
            or not parts.path.strip("/")):
        raise ValueError("Paste the HTTPS campaign link for this marketplace.")
    return urlunsplit(("https", host, parts.path.rstrip("/"), parts.query, ""))


def add_arguments(parser):
    parser.add_argument("--source", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--rules", default="")
    parser.add_argument("--platforms", nargs="+", required=True)
    parser.add_argument("--cpm")
    parser.add_argument("--min-views", type=int)
    parser.add_argument("--cap-per-post")
    parser.add_argument("--budget-left")
    parser.add_argument("--end-date")
    parser.add_argument("--footage", nargs="+", action="extend", default=[], metavar="URL")
    parser.add_argument("--rule-document", nargs=2, action="append", default=[], metavar=("URL", "TEXT"))


def _amount(raw, label, positive=False):
    if raw is None:
        return None
    try:
        number = float(raw)
        if math.isfinite(number) and (number > 0 if positive else number >= 0):
            return number
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{label} must be a finite {'positive' if positive else 'nonnegative'} number.")


def _end_date(raw):
    if raw is None:
        return None
    try:
        if len(raw) == 10:
            return datetime.combine(date.fromisoformat(raw), time.max, timezone.utc).isoformat()
        value = datetime.fromisoformat(raw)
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    raise ValueError("Use YYYY-MM-DD or an ISO timestamp with a time zone.")


def expired_reason(campaign, now):
    if campaign.status == "done":
        return "Campaign ended."
    if campaign.ends_at:
        try:
            end = datetime.fromisoformat(campaign.ends_at)
        except ValueError:
            return "Campaign end date is unreadable."
        if now >= end.replace(tzinfo=end.tzinfo or timezone.utc):
            return "Campaign end date passed."
    if campaign.budget_left_usd == 0:
        return "Campaign budget is exhausted."
    return None


def score(conn, cfg, campaign, now, *, priors=None):
    from .scout.scoring import score as scout_score

    extra = rulelinks.text(conn, campaign)
    combined = "\n".join(filter(None, (campaign.brief_text, extra)))
    scored = scout_score(replace(campaign, brief_text=combined), cfg, now=now, priors=priors,
                         has_logo=campaignlogo.has_logo(conn, campaign.id))
    scored.brief_text = campaign.brief_text
    return scored


def revision(campaign, rules: str) -> str:
    """The written rules a clip was made and checked for."""
    payload = [campaign.id, campaign.brief_text, rules, campaign.required_tags, campaign.required_mentions]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def has_brief_evidence(campaign, evidence: dict, rules: str) -> bool:
    """True when the clip passed its checks against the rules the campaign has now."""
    machine = evidence.get("machine_rules")
    picture = evidence.get("picture_check")
    return (evidence.get("campaign_id") == campaign.id and isinstance(machine, dict) and bool(machine)
            and evidence.get("brief_revision") == revision(campaign, rules)
            and not evidence.get("exclude_reason")
            and not (isinstance(picture, dict) and picture.get("passed") is False))


def intake_problem(campaign):
    if len(campaign.brief_text.strip()) < 20:
        return "Paste the full campaign rules."
    if not campaign.cpm_by_platform:
        return "Enter the pay per 1,000 views."
    inputs = campaign.score_factors.get("inputs", {})
    return inputs.get("footage_problem")


def _footage(urls):
    checked, problems = [], []
    for url in dict.fromkeys(u.strip() for u in urls):
        if approval_policy.is_hand_market_url(url):
            problems.append(f"Use a footage link outside the marketplace: {url}")
            continue
        try:
            with rulelinks.public_client(timeout=8.0) as client:
                result = vod.check_source_url(url, client=client)
        except Exception:
            problems.append(f"Footage could not be checked: {url}")
            continue
        if not result.ok:
            problems.append(f"Footage could not be checked: {result.reason}")
        elif approval_policy.is_hand_market_url(result.canonical_url):
            problems.append(f"Use a footage link outside the marketplace: {url}")
        else:
            checked.append(result.canonical_url)
    return list(dict.fromkeys(checked)), next(iter(problems), None)


def add(conn, cfg, ns, now):
    from . import loop

    src = approval_policy.source_key(ns.source)
    if src not in SOURCES:
        raise ValueError("Choose clipping, tryshoot, or promotefun.")
    url = page_url(src, ns.url.strip())
    title = ns.title.strip()
    if not title:
        raise ValueError("Enter a campaign title.")
    platforms = list(dict.fromkeys(p.strip().lower() for arg in ns.platforms for p in arg.split(",")))
    if any(p not in PLATFORMS for p in platforms):
        raise ValueError("Use youtube, instagram or tiktok for platforms.")
    if ns.min_views is not None and ns.min_views < 0:
        raise ValueError("Minimum views must be a nonnegative integer.")
    cpm = _amount(ns.cpm, "Pay per 1,000 views", positive=True)
    cap = _amount(ns.cap_per_post, "Cap per post", positive=True)
    budget = _amount(ns.budget_left, "Budget left")
    ends = _end_date(ns.end_date)
    cid = f"{src}-{hashlib.sha256(url.encode()).hexdigest()[:24]}"
    camp = Campaign(cid, src, url, title=title, brief_text=ns.rules.strip(), platforms=platforms,
                    cpm_by_platform=dict.fromkeys(platforms, cpm) if cpm is not None else {},
                    min_views=ns.min_views, max_payout_per_clip=cap, budget_left_usd=budget,
                    ends_at=ends, fetched_at=iso(now))
    camp.score_factors = {"inputs": {"payout_type": "cpm", "pasted_campaign": True, "pasted_footage": ns.footage}}
    docs = dict(ns.rule_document)
    entries = rulelinks.pasted_entries(camp, docs, now)
    extra = rulelinks.text(conn, camp, entries=entries)
    if why := joinpolicy.topic(camp, extra):
        raise ValueError(f"Campaign refused: {why}.")
    document_urls = set(rulelinks.links(camp))
    footage, footage_problem = _footage([u for u in ns.footage if u.strip() not in document_urls])
    camp.source_footage_urls = footage
    combined = f"{camp.brief_text}\n{extra}"
    camp.min_followers = compliance.extract_min_followers(combined)
    camp.required_tags, camp.required_mentions = compliance.extract_required_tags_and_mentions(combined)
    camp.score_factors["inputs"]["footage_problem"] = footage_problem
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = db.get_campaign(conn, cid)
        if old and old.status == "done":
            raise ValueError("This campaign was ended by the owner.")
        camp.status = "joined" if old and old.status == "joined" else "open"
        previous_rules = rulelinks.text(conn, old) if old else ""
        rulelinks.save_pasted(conn, cid, entries)
        if old and (old.title != title or old.brief_text != camp.brief_text or extra != previous_rules):
            conn.execute("DELETE FROM kv WHERE key=?", (f"{fairrules.OK_PREFIX}{cid}",))
        camp = score(conn, cfg, camp, now)
        if any(code.startswith("gambling_or_adult:") for code in camp.score_factors["gate_reasons"]):
            raise ValueError("Campaign refused: gambling or adult content.")
        conn.execute("DELETE FROM profit_scores WHERE campaign_id=?", (cid,))
        if old and old.source_footage_urls != camp.source_footage_urls:
            conn.execute("DELETE FROM kv WHERE key IN (?,?)", (f"{rulelinks.DOC_PREFIX}{cid}", f"fail:fetch:{cid}"))
        why = expired_reason(camp, now) or loop.campaign_block(conn, camp, now, cfg=cfg)
        db.save_campaign(conn, camp, status=camp.status)
    return {"id": cid, "status": "held" if why else "added", "reason": why, "updated": old is not None}


def end(conn, cid):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        camp = db.get_campaign(conn, cid)
        if not approval_policy.pasted_campaign(camp):
            raise ValueError("Unknown pasted campaign.")
        conn.execute("DELETE FROM profit_scores WHERE campaign_id=?", (cid,))
        db.set_campaign_status(conn, cid, "done")
    return {"id": cid, "status": "ended"}


def work_problem(conn, campaign, cfg):
    if problem := intake_problem(campaign):
        return problem
    gates = campaign.score_factors.get("gate_reasons") or []
    if gates:
        return f"Campaign score check: {gates[0]}"
    if cfg is None:
        return None
    accounts = [a for a in cfg.active_accounts() if a.platform in campaign.platforms]
    if not accounts:
        if campaign.min_followers:
            return f"An eligible account needs at least {campaign.min_followers:,} followers."
        return None
    rules = rulelinks.text(conn, campaign)
    blocks = [
        [reason for reason in compliance.check_campaign_for_account(
            campaign, account, compliance.get_account_followers(conn, account),
            rules_text=rules, conn=conn,
        ) if reason != "must_use_provided_sound"]
        for account in accounts
    ]
    if all(blocks):
        if campaign.min_followers and all(any(r.startswith("min_followers_unmet:") for r in b) for b in blocks):
            return f"An eligible account needs at least {campaign.min_followers:,} followers."
        return f"Account rules: {blocks[0][0]}"
    return None


def work_stop(conn, cfg, campaign, now):
    from . import loop

    return (expired_reason(campaign, now) or loop.campaign_block(conn, campaign, now, cfg)
            or ("Join the campaign by hand first." if campaign.status != "joined" else None))


def join(conn, cfg, cid, owner_joined):
    from . import loop

    now = datetime.now(timezone.utc)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        camp = db.get_campaign(conn, cid)
        why = "PAUSE file present" if cfg.paused else expired_reason(camp, now)
        if not why:
            if pause := db.paused_flag(conn, cid, now):
                why = pause["text"].strip() or "Campaign is paused."
            else:
                why = loop.campaign_block(conn, camp, now, cfg=cfg)
        if why:
            return {"action": "skip", "campaign": cid, "reason": why}
        if camp.status == "joined":
            status = "already_joined"
        elif owner_joined:
            db.set_campaign_status(conn, cid, "joined")
            status = "joined"
        else:
            status = loop.NEEDS_OWNER_JOIN
    return {"action": "join", "campaign": cid, "status": status}


def handed_in(conn, clip_id, now):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT p.id, p.post_url, c.campaign_id FROM clip_reviews r "
            "JOIN posts p ON p.clip_id=r.clip_id AND p.account_id=r.account_id "
            "JOIN clips c ON c.id=r.clip_id "
            "WHERE r.clip_id=? AND p.status='published' AND p.verified_public=1 AND p.post_url!='' "
            "ORDER BY p.id DESC LIMIT 1",
            (clip_id,),
        ).fetchone()
        camp = db.get_campaign(conn, row["campaign_id"]) if row else None
        if not approval_policy.pasted_campaign(camp):
            raise ValueError("Record a public post for a pasted campaign first.")
        prior = conn.execute("SELECT campaign_id, status FROM submissions WHERE post_id=?", (row["id"],)).fetchone()
        if prior and (prior["campaign_id"] != row["campaign_id"] or prior["status"] not in db.HANDED_IN or prior["status"] == "rejected"):
            raise ValueError("This post already has a different submission record.")
        db.insert_submission(conn, post_id=row["id"], campaign_id=row["campaign_id"],
                             marketplace_ref="owner handed in", submitted_at=iso(now))
    return {"id": clip_id, "state": "handed_in", "post_url": row["post_url"]}
