"""Chat setup support: read-only unified snapshot, tool guide, and topic/niche settings (CH1-CH3).

All functions here stay strictly within the bot's checked state files:
- `verb_setup_state`: zero network calls, zero browser launches, zero file writes.
- `verb_topics_set`: validated, normalized, atomic, idempotent writes to accounts.yaml.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import niche
from . import config as config_mod
from .config import Config

MAX_TOPICS = 12
MAX_TOPIC_LEN = 60

# Fixed machine-readable tool guide mapping 1:1 to checked commands (CH1, CH3).
SETUP_TOOL_GUIDE: tuple[dict[str, Any], ...] = (
    {
        "name": "get_state",
        "verb": "setup-state",
        "flags": [],
        "mutates": False,
        "confirm_required": False,
        "description": "Read the real setup state of accounts, AI, platforms, topics, limits, appeals, and bot.",
    },
    {
        "name": "set_ai_engine",
        "verb": "set-llm",
        "flags": ["--engine"],
        "mutates": True,
        "confirm_required": False,
        "description": "Pick who runs the AI: publik (recommended), claude, gemini, or ollama.",
    },
    {
        "name": "connect_account",
        "verb": "account-signin-start",
        "flags": ["--platform", "--id"],
        "mutates": True,
        "confirm_required": False,
        "description": "Open the browser sign-in window to connect a YouTube, Instagram, or TikTok account.",
    },
    {
        "name": "check_account",
        "verb": "account-check",
        "flags": ["--id"],
        "mutates": False,
        "confirm_required": False,
        "description": "Check whether an account sign-in session is still valid.",
    },
    {
        "name": "enable_posting",
        "verb": "account-set",
        "flags": ["--id", "--posting"],
        "mutates": True,
        "confirm_required": True,
        "description": "Turn automatic posting on or off for a connected account (turning on asks for a click).",
    },
    {
        "name": "remove_account",
        "verb": "account-remove",
        "flags": ["--id", "--purge"],
        "mutates": True,
        "confirm_required": True,
        "description": "Remove an account from PublikClip (always asks for a click).",
    },
    {
        "name": "set_platform_clips",
        "verb": "marketplaces-set",
        "flags": ["--name", "--new-clips"],
        "mutates": True,
        "confirm_required": False,
        "description": "Enable or pause new clips from a clipping platform (clipster, vyro, contentrewards).",
    },
    {
        "name": "set_topics",
        "verb": "topics-set",
        "flags": ["--topics", "--account-id"],
        "mutates": True,
        "confirm_required": False,
        "description": "Save preferred clip topics and account niche lanes (gaming, sports, music, general, or custom).",
    },
    {
        "name": "set_campaign",
        "verb": "campaign-set",
        "flags": ["--id", "--action"],
        "mutates": True,
        "confirm_required": False,
        "description": "Mark a campaign as work or skip.",
    },
    {
        "name": "set_profit_profile",
        "verb": "profit-set",
        "flags": ["--profile", "--enabled"],
        "mutates": True,
        "confirm_required": False,
        "description": "Choose the campaign picking profile (max, steady, bold, wins).",
    },
    {
        "name": "set_limits",
        "verb": "limits-set",
        "flags": ["--posting-hours", "--paid-per-day", "--min-gap-minutes", "--disk-cap-gb", "--hold-new-clips"],
        "mutates": True,
        "confirm_required": False,
        "description": "Set daily posting limits, active posting hours, gap between posts, disk cap, or hold mode.",
    },
    {
        "name": "set_appeals_mode",
        "verb": "appeals-settings-set",
        "flags": ["--mode", "--about"],
        "mutates": True,
        "confirm_required": False,
        "description": "Set appeals mode (auto, ask, off) and optional channel description.",
    },
    {
        "name": "send_appeal",
        "verb": "appeal-send",
        "flags": ["--id"],
        "mutates": True,
        "confirm_required": True,
        "description": "Send a pending appeal to the platform (always asks for a click).",
    },
    {
        "name": "start_bot",
        "verb": "bot-start",
        "flags": [],
        "mutates": True,
        "confirm_required": True,
        "description": "Start the local posting bot (always asks for a click).",
    },
    {
        "name": "stop_bot",
        "verb": "bot-stop",
        "flags": [],
        "mutates": True,
        "confirm_required": False,
        "description": "Stop the local posting bot.",
    },
)


def normalize_topics(raw: str | None) -> tuple[list[str], str | None]:
    """Parse and validate comma-separated topics (CH2)."""
    if raw is None or not isinstance(raw, str):
        return [], "Pass at least one topic."
    parts = [p.strip() for p in raw.split(",")]
    items: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part:
            continue
        if len(part) > MAX_TOPIC_LEN:
            return [], f"Each topic must be at most {MAX_TOPIC_LEN} characters."
        if any(ord(c) < 32 or ord(c) == 127 for c in part):
            return [], "Topics cannot contain control characters."
        key = part.lower()
        if key not in seen:
            seen.add(key)
            items.append(part)
    if not items:
        return [], "Pass at least one topic."
    if len(items) > MAX_TOPICS:
        return [], f"Pass at most {MAX_TOPICS} topics."
    return items, None


def read_topics(cfg: Config) -> dict[str, Any]:
    """Read configured global topics, per-account niches, and derived lanes (CH1)."""
    raw_pref = cfg.settings.get("topics")
    preferred: list[str] = []
    seen_pref: set[str] = set()
    if isinstance(raw_pref, list):
        for item in raw_pref:
            text = str(item or "").strip()
            if text and len(text) <= MAX_TOPIC_LEN and all(ord(c) >= 32 and ord(c) != 127 for c in text):
                k = text.lower()
                if k not in seen_pref:
                    seen_pref.add(k)
                    preferred.append(text)
    elif isinstance(raw_pref, str) and raw_pref.strip():
        parsed, err = normalize_topics(raw_pref)
        if not err:
            preferred = parsed

    by_account: dict[str, str] = {}
    lanes: list[str] = []
    seen_lanes: set[str] = set()

    def _add_lane(text: str) -> None:
        if not text:
            return
        lane = niche.account_lane(text)
        if lane not in seen_lanes:
            seen_lanes.add(lane)
            lanes.append(lane)

    for topic in preferred:
        _add_lane(topic)
    for acct in cfg.accounts:
        cleaned = str(acct.niche or "").strip()
        by_account[acct.id] = cleaned
        if cleaned:
            _add_lane(cleaned)

    return {
        "preferred": preferred,
        "lanes": lanes,
        "by_account": by_account,
    }


def _safe_appeals_summary(cfg: Config) -> dict[str, Any]:
    """Read appeals settings without ever creating or writing state.db (CH1)."""
    raw = cfg.settings.get("appeals") if isinstance(cfg.settings, dict) else None
    sec = raw if isinstance(raw, dict) else {}
    mode = str(sec.get("mode") or "ask").strip().lower()
    if mode not in ("auto", "ask", "off"):
        mode = "ask"
    about = str(sec.get("about") or "").strip()
    return {
        "mode": mode,
        "about": about,
    }


def verb_setup_state(
    cfg: Config,
    *,
    now: datetime | None = None,
    procs: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> dict[str, Any]:
    """Return a single read-only setup snapshot + fixed tool guide (CH1, CH3)."""
    from . import appbridge, signin

    st = appbridge.verb_status(cfg, now=now, procs=procs)
    br = signin.verb_browser_status()
    lim = appbridge.verb_limits_get(cfg)
    mkts = appbridge.verb_marketplaces_get(cfg)
    prof = appbridge.verb_profit_get(cfg, now=now)
    nxt = signin.verb_next(cfg, now=now, procs=procs)

    niche_by_id = {a.id: str(a.niche or "").strip() for a in cfg.accounts}
    enriched_accounts: list[dict[str, Any]] = []
    for row in st.get("accounts") or []:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("id") or "")
        n_text = niche_by_id.get(aid, "")
        enriched = dict(row)
        enriched["niche"] = n_text
        enriched["lane"] = niche.account_lane(n_text)
        enriched_accounts.append(enriched)

    appeals_summary = _safe_appeals_summary(cfg)
    if cfg.db_path.exists():
        ap = appbridge.verb_appeals_list(cfg, now=now)
        if ap.get("ok"):
            appeals_summary["pending_count"] = len(ap.get("appeals") or [])
            if isinstance(ap.get("settings"), dict):
                if ap["settings"].get("mode") in ("auto", "ask", "off"):
                    appeals_summary["mode"] = ap["settings"]["mode"]
                if "about" in ap["settings"]:
                    appeals_summary["about"] = str(ap["settings"].get("about") or "")
    else:
        appeals_summary["pending_count"] = 0

    return {
        "ok": True,
        "home": str(cfg.home),
        "stage": nxt.get("stage", "running"),
        "ready": bool(nxt.get("ready", False)),
        "llm": st.get("llm"),
        "browser_ready": bool(br.get("ok") and br.get("ready")),
        "bot": st.get("bot") or {"running": False, "pid": None},
        "accounts": enriched_accounts,
        "limits": {k: lim[k] for k in ("posting_hours", "paid_per_day", "min_gap_minutes", "disk_cap_gb", "hold_new_clips") if k in lim} if lim.get("ok") else {},
        "marketplaces": mkts.get("marketplaces") if mkts.get("ok") else [],
        "appeals": appeals_summary,
        "profit": {
            "profile": prof.get("profile") if prof.get("ok") else None,
            "enabled": prof.get("enabled") if prof.get("ok") else None,
        },
        "topics": read_topics(cfg),
        "next": {
            "stage": nxt.get("stage"),
            "ready": bool(nxt.get("ready", False)),
            "human_required": bool(nxt.get("human_required", False)),
            "why_human": nxt.get("why_human"),
            "summary": nxt.get("summary") or "",
            "done": nxt.get("done") or [],
        },
        "tools": [dict(t) for t in SETUP_TOOL_GUIDE],
    }


def verb_topics_set(
    cfg: Config,
    *,
    topics: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Validate and save global topics or an account's niche atomically (CH2)."""
    from . import appbridge

    items, err = normalize_topics(topics)
    if err:
        return {"ok": False, "code": "invalid_topics", "error": err}

    joined = ", ".join(items)
    if account_id is not None and str(account_id).strip():
        aid = str(account_id).strip()
        acct = cfg.account(aid)
        if acct is None:
            return {"ok": False, "code": "no_such_account", "error": f"Unknown account: {aid}."}
        if str(acct.niche or "").strip() != joined:
            appbridge.yaml_update_account(cfg.accounts_file, acct.id, {"niche": joined})
    else:
        existing_pref = read_topics(cfg)["preferred"]
        if existing_pref != items:
            appbridge.yaml_set_setting(cfg.accounts_file, "topics", items)
        for acct in cfg.accounts:
            if acct.active and not str(acct.niche or "").strip():
                appbridge.yaml_update_account(cfg.accounts_file, acct.id, {"niche": joined})

    fresh = config_mod.load(Path(cfg.home))
    return {
        "ok": True,
        "topics": read_topics(fresh),
    }
