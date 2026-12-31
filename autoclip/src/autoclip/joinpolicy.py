"""What the owner never works for, whatever it pays, and rules only the owner can accept.

Two answers, both from text already stored (nothing here touches the network):
  topic(...)  a campaign that is about gambling, paid mystery packs, investments, politics or an unsupported health or
              money claim, or that asks for engagement from second accounts. Never joined or worked.
  legal(...)  rules that hold the clipper liable. Joining to read the rules is fine, but no work is done for the
              campaign and it is listed for the owner.
A judgement call no pattern can make is kept by hand under the kv key `never_join:<campaign id>` (value: the reason)."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote

NEVER_PREFIX = "never_join:"
ASSET_NAMES_PREFIX = "campaign_assets:"
_MAX_RECORDED_ASSETS = 200

# Well-known gambling and betting brands and common spelling variants.
# Ordinary English uses of "stake" ("high stakes", "stake your claim") and "bet" ("I bet", "bet you can't")
# must NEVER match these patterns.
GAMBLING_BRAND_PATTERNS: tuple[str, ...] = (
    r"\b1\s*x[\s._-]*bet\b",
    r"\b1\s*x[\s._-]*(?:casino|slots|games|sport)\b",
    r"\b1\s*win\b",
    r"\bstake\.(?:com|us|bet|gg|io|ac|kim|games|ceo)\b",
    r"\bstake\s+(?:casino|sportsbook|betting|bets?|slots?|gambling|poker|promo|bonus)\b",
    r"\bbetway\b",
    r"\brain\s*bet\b",
    r"\broo\s*bet\b",
    r"\bduel\s*bits\b",
    r"\bjackpot\s*city\b",
    r"\broll\s*bit\b",
    r"\bbc\s*\.\s*game\b",
    r"\bbc[\s_-]?game\b",
    r"\bbet\s*365\b",
    r"\bbet\s*mgm\b",
    r"\bbet\s*online\b",
    r"\bbet\s*rivers\b",
    r"\bbet\s*fair\b",
    r"\bbetsson\b",
    r"\bbet\s*victor\b",
    r"\bbetfred\b",
    r"\bbetano\b",
    r"\bbetsafe\b",
    r"\bdraft\s*kings\b",
    r"\bfan\s*duel\b",
    r"\bprize\s*picks\b",
    r"\bbovada\b",
    r"\bmy\s*bookie\b",
    r"\bpinnacle\s+(?:sportsbook|betting|casino|odds)\b",
    r"\bunibet\b",
    r"\b888\s*(?:casino|sport|poker)\b",
    r"\bpoker\s*stars\b",
    r"\bgg\s*poker\b",
    r"\bparty\s*poker\b",
    r"\bcaesars\s+sportsbook\b",
    r"\bespn\s+bet\b",
    r"\bpoints\s*bet\b",
    r"\bhard[\s._-]*rock[\s._-]*bet\b",
    r"\bpari\s*match\b",
    r"\bmel\s*bet\b",
    r"\bmost\s*bet\b",
    r"\b22\s*bet\b",
    r"\b20\s*bet\b",
    r"\bvavada\b",
    r"\bcloud\s*bet\b",
    r"\bgamdom\b",
    r"\bshuffle\.(?:com|io)\b",
    r"\bshuffle\s+(?:casino|sportsbook|betting)\b",
    r"\bcsgo\s*(?:roll|empire|luck|fast|500)\b",
    r"\bsportsbet\.io\b",
    r"\bbit\s*casino\b",
    r"\bchumba\s+casino\b",
    r"\bslots\.lv\b",
    r"\bignition\s+casino\b",
    r"\bsuper\s*slots\b",
    r"\bwild\s+casino\b",
    r"\bpin[- ]?up\s+(?:casino|bet)\b",
    r"\bleon\s*bet\b",
    r"\bladbrokes\b",
    r"\bwilliam\s+hill\b",
    r"\bpaddy\s+power\b",
    r"\bpolymarket\b",
    r"\bkalshi\b",
    r"\bunderdog\s+fantasy\b",
    r"\bpinnacle\.(?:com|bet)\b",
    r"\b(?:promot\w+|sponsor\w*(?:\s+by)?|advertis\w+)\s+pinnacle\b(?!\s+of\b)",
    r"\bpulsz\b",
    r"\bwow\s*vegas\b",
    r"\blucky\s*land\b(?:\s+slots)?",
    r"\bhell\s*case\b",
    r"\bskin\.club\b",
    r"\bcsgo\s*win\b",
    r"\bcase\s*hug\b",
    r"\bjam\s*skins\b",
    r"\bbetim\b",
    r"\bgambana\b",
    r"\bthrill\.com\b",
)
# One dot, dash or underscore may stand between the two halves of a name ("Draft-Kings", "Bet.MGM").
GAMBLING_BRAND_PATTERNS = tuple(p.replace(r"\s*", r"(?:\s*|[._-])") for p in GAMBLING_BRAND_PATTERNS)

# Generic gambling and betting wording (carefully excludes ordinary uses of "stake" and "bet").
GAMBLING_WORDING_PATTERNS: tuple[str, ...] = (
    r"\bgambl(?:ing|e|er|ers)\b",
    r"\bcasinos?\b",
    r"\bsportsbooks?\b",
    r"\bbookmakers?\b",
    r"\bbookies?\b",
    r"\bsports?\s+betting\b",
    r"\b(?:online|live|crypto|esports?)\s+betting\b",
    r"\bbetting\s+(?:app|site|platform|tips?|picks?|odds|bonus|promo|code|account|sponsor|partner)s?\b",
    r"\bplace\s+(?:a\s+|your\s+)?bets?\b",
    r"\b(?:bonus|free|sports?)\s+bets?\b",
    r"\bparlays?\b",
    r"\bslots?\s+(?:site|machine|game|bonus|app)s?\b",
    r"\bonline\s+slots?\b",
    r"\bfree\s+spins?\b",
    r"\bwager(?:s|ing)?\b",
    r"(?<!chat )\broulette\b",
    r"\bblackjack\b",
    r"\b(?:online\s+poker|poker\s+(?:room|site|app|club|table)s?)\b",
    r"\b(?:first[- ]?)?deposit\s+bonus(?:es)?\b",
    r"\bmatch(?:ed)?\s+deposit\b",
    r"\b(?:bonus|promo|referral)\s+code\b[^.!?\n]{0,45}\b(?:bet|bets|betting|casino|sportsbook|deposit|wager|spins?|odds|gambl\w*)\b",
    r"\b(?:bet|bets|betting|casino|sportsbook|deposit|wager|spins?|odds|gambl\w*)\b[^.!?\n]{0,45}\b(?:bonus|promo)\s+code\b",
    r"\bprediction\s+markets?\b",
)

_GAMBLING_RE = re.compile("|".join((*GAMBLING_BRAND_PATTERNS, *GAMBLING_WORDING_PATTERNS)), re.I)

_TOPICS: list[tuple[str, str]] = [
    ("gambling or betting", "|".join((*GAMBLING_BRAND_PATTERNS, *GAMBLING_WORDING_PATTERNS))),
    ("paid mystery packs", r"\b(?:mystery (?:pack|box)(?:es|s)?|(?:pack|case|box) opening site|rips? packs?|pack rips?|modo rips)\b"),
    ("shares or investments", r"\b(?:invest (?:in(?! (?:yourself|themselves|himself|herself|your|their|people)\b)|now|today)|investment (?:opportunity|platform|app)|buy (?:shares|stock)|"
                              r"stock(?:s)? (?:picks?|tips?)|pre-?ipo|reg(?:ulation)? (?:a\+?|cf)|(?:token|coin) (?:pre)?sale|memecoins?|meme coins?|"
                              r"crypto(?:currency)? (?:token|coin|project|exchange|trading)|forex|day ?trading|trading (?:signals?|bot|course))\b"),
    ("politics", r"\b(?:politics|political|politicians?|election|republicans?|democrats?|congress(?:man|woman)|senators?|"
                 r"maga|tucker carlson|left[- ]wing|right[- ]wing)\b"),
    ("health claims", r"\b(?:peptides?|weight[- ]loss|lose weight|fat[- ]burn\w*|testosterone|cures?|glp-?1|"
                      r"(?:boosts?|supports?|improves?) (?:your )?(?:immunity|immune system|metabolism|gut health|hormones?))\b"),
    ("money claims", r"\b(?:passive income|get rich|financial freedom|make \$ ?\d[\d,]* (?:a|per) (?:day|week|month)|quit your job|making money online|business credit\b[^.!?;]{0,25}\bfunding|scaling past \$ ?\d[\d,]*k? (?:a|per) (?:day|week|month))\b"),
]
_SECOND_ACCOUNT = re.compile(
    r"\b(?:second|2nd|alt|alternate|another|other|different|burner) accounts?\b[^.!?;\n]{0,60}\b(?:comments?|like|engage\w*|reply|replies)\b|"
    r"\b(?:comments?|like|engage\w*|reply|replies)\b[^.!?;\n]{0,60}\b(?:second|2nd|alt|alternate|another|other|different|burner) accounts?\b", re.I)
_LEGAL = re.compile(
    r"\bindemnif\w+|\bhold harmless\b|\blegally (?:binding|responsible|liable)\b|\bliquidated damages\b|\bbreach of contract\b|"
    r"\bgoverning law\b|\bbinding arbitration\b|\bwaives? (?:any|all) (?:rights?|claims?)\b|"
    r"\b(?:clippers?|creators?|participants?|you) (?:is|are|will be|shall be|may be|can be)(?: \w+){0,2} (?:liable|sued)\b|"
    r"\b(?:face|result in|lead to|pursue|take) (?:\w+ )?legal action\b", re.I)
_NEGATOR = re.compile(r"\b(?:no|not|never|avoid|without|don'?t|do not|non|free of|ban(?:ned)?|prohibited)\b", re.I)
_CALL = (r"\s+(?:(?:please|always|instead|then|just|only|also|you|clippers?|clips?|must|should|need to|have to|make sure to|be sure to)\s+){0,4}"
         r"(?:promote|advertise|download|visit|join|tag|mention|link|include|add|show|feature|use|try|play|deposit|register|sign up|"
         r"check out|shout out|talk about|post about|say|name|plug)\b")
_BUT_CALL = re.compile(r"\b(?:but|instead|rather)\b,?" + _CALL, re.I)
_NEXT_CALL = re.compile(r"(?:,|:|\s-|\u2013|\u2014|\band\b|\bthen\b)" + _CALL, re.I)
_VERB_LIST = re.compile(r"\b(?:that|which|who|to|may|can|allowed)\b", re.I)


def _negated(text: str, start: int) -> bool:
    """A ban in the same sentence covers the words at `start`: no later clause between them asks for a promotion.

    "No casino clips, promote X" asks for X; "do not mention, promote or link X" still bans it."""
    before = re.split(r"[.!?;\n](?=\s|$)|[!?;\n]", text[max(0, start - 140):start])[-1]
    for n in _NEGATOR.finditer(before):
        between = before[n.end():]
        if len(between) > 60 or _BUT_CALL.search(between):
            continue
        if nxt := _NEXT_CALL.search(between):
            noun = n.group(0).lower() in {"no", "avoid", "without", "non", "free of"} or (
                n.group(0).lower() == "not" and re.match(r"\s+(?:an?|the|about|affiliated|related|sponsored)\b", between, re.I))
            if noun and not _VERB_LIST.search(between[:nxt.start()]):
                continue
        return True
    return False


_COMPILED = [(name, re.compile(rx, re.I)) for name, rx in _TOPICS]


def _hit(rx: "re.Pattern[str]", text: str) -> bool:
    """`rx` is stated in `text` outside of a ban ("no politics, gambling or drugs" says the campaign is clean)."""
    return any(not _negated(text, m.start()) for m in rx.finditer(text))


_BAN_HEADING = re.compile(r"^\s*(?:#{1,6}\s*)?(?:do\s+not|don'?t)\s*:?\s*$", re.I)
_BULLET_LINE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
_SECTION_HEADING = re.compile(r"^\s*(?:#{1,6}\s+|[A-Za-z][^:\n]{0,45}:)")


def _strip_ban_sections(text: str) -> str:
    """Drop lines under a 'Do NOT' or 'Don\'t' heading so forbidden examples are not read as the campaign's topic."""
    kept: list[str] = []
    in_ban = False
    saw_item = False
    saw_blank = False
    for line in (text or "").splitlines():
        if _BAN_HEADING.match(line):
            in_ban = True
            saw_item = False
            saw_blank = False
            continue
        if in_ban:
            if not line.strip():
                saw_blank = True
                continue
            if _BULLET_LINE.match(line):
                saw_item = True
                saw_blank = False
                continue
            if _SECTION_HEADING.match(line) or (saw_item and saw_blank):
                in_ban = False
                kept.append(line)
                continue
            saw_item = True
            continue
        kept.append(line)
    return "\n".join(kept)


def _normalize_identifier_text(text: str) -> str:
    """Expose brand tokens embedded in URLs, folder paths, or underscore-separated filenames."""
    decoded = unquote(str(text or ""))
    # Keep dots intact so domains like Stake.com and BC.Game match, while splitting path/underscore separators.
    spaced = re.sub(r"[_/\\]+", " ", decoded)
    return f"{decoded}\n{spaced}" if spaced != decoded else decoded


def gambling_hit(text: str, *, skip_negated: bool = True) -> str | None:
    """Return the matched gambling/betting brand or phrase in `text`, else None."""
    if not text or not str(text).strip():
        return None
    scan = _strip_ban_sections(str(text)) if skip_negated else str(text)
    if not skip_negated:
        scan = _normalize_identifier_text(scan)
    for m in _GAMBLING_RE.finditer(scan):
        if skip_negated and _negated(scan, m.start()):
            continue
        return " ".join(m.group(0).split())
    return None


def record_asset_names(conn: sqlite3.Connection | None, campaign_id: str, names: Iterable[str]) -> None:
    """Persist discovered provided-asset filenames, folder names, and share titles for policy checks."""
    if conn is None or not campaign_id:
        return
    clean_new = [str(n).strip() for n in names if str(n or "").strip()]
    if not clean_new:
        return
    key = f"{ASSET_NAMES_PREFIX}{campaign_id}"
    existing: list[str] = []
    try:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row and row[0]:
            loaded = json.loads(row[0])
            if isinstance(loaded, list):
                existing = [str(x) for x in loaded if str(x or "").strip()]
    except Exception:
        existing = []
    merged = list(dict.fromkeys([*existing, *clean_new]))[:_MAX_RECORDED_ASSETS]
    if merged == existing:
        return
    try:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(merged)),
        )
        conn.commit()
    except Exception:
        pass


def asset_names(conn: sqlite3.Connection | None, campaign_id: str) -> list[str]:
    """Return recorded asset and folder names for `campaign_id`."""
    if conn is None or not campaign_id:
        return []
    out: list[str] = []
    try:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (f"{ASSET_NAMES_PREFIX}{campaign_id}",)).fetchone()
        if row and row[0]:
            loaded = json.loads(row[0])
            if isinstance(loaded, list):
                out.extend(str(x) for x in loaded if str(x or "").strip())
    except Exception:
        pass
    try:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (f"campaign_logo:{campaign_id}",)).fetchone()
        if row and row[0]:
            rec = json.loads(row[0])
            if isinstance(rec, dict):
                for fld in ("name", "refused_name", "path", "source_url"):
                    val = str(rec.get(fld) or "").strip()
                    if fld == "path":  # the folder is ours, only the file name can say something
                        val = Path(val).name
                    if val:
                        out.append(val)
    except Exception:
        pass
    try:
        srows = conn.execute("SELECT path, url FROM sources WHERE campaign_id=?", (campaign_id,)).fetchall()
        for sr in srows:
            for val in (sr[0], sr[1]):
                s = str(val or "").strip()
                if s:
                    out.append(s)
    except Exception:
        pass
    return list(dict.fromkeys(out))


def _required_fields_text(campaign: Any) -> str:
    """Collect required words, required links, bio links, and asset URLs stored on `campaign`."""
    parts: list[str] = []
    for attr in ("url", "logo_url", "bio_link", "caption", "required_words", "required_links",
                 "required_mentions", "required_tags"):
        val = getattr(campaign, attr, None)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, (list, tuple, set)):
            parts.extend(str(x).strip() for x in val if str(x or "").strip())
    for u in (getattr(campaign, "source_footage_urls", None) or []):
        s = str(u or "").strip()
        if s:
            parts.append(s)
    sf = getattr(campaign, "score_factors", None)
    if isinstance(sf, dict):
        cb = sf.get("clipster_brief")
        if isinstance(cb, dict):
            for r in cb.get("rows") or []:
                if isinstance(r, dict) and r.get("kind") != "dont":
                    q = str(r.get("quote") or "").strip()
                    if q:
                        parts.append(q)
                    for lk in r.get("links") or []:
                        ls = str(lk or "").strip()
                        if ls:
                            parts.append(ls)
            for lk in cb.get("links") or []:
                ls = str(lk or "").strip()
                if ls:
                    parts.append(ls)
        inputs = sf.get("inputs")
        if isinstance(inputs, dict):
            for k in (
                "brand", "sponsor", "creator", "website", "url", "bio_link",
                "required_words", "required_links", "required_caption", "required_hashtags",
                "wording_must", "caption_guidance", "on_screen_text", "assets", "asset_urls",
                "logo_url", "folder_name", "category",
            ):
                val = inputs.get(k)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
                elif isinstance(val, (list, tuple)):
                    parts.extend(str(x).strip() for x in val if str(x or "").strip())
    return "\n".join(parts)


def topic(campaign: Any, extra_text: str = "", *, conn: sqlite3.Connection | None = None) -> str | None:
    """Why this campaign is never worked, else None.
    Gambling and betting are checked across title, brief, linked rule documents, required words/links,
    and recorded provided asset/folder names. Other topics are read from title and brief."""
    own = _strip_ban_sections(f"{getattr(campaign, 'title', '') or ''}\n{getattr(campaign, 'brief_text', '') or ''}")
    req_text = _required_fields_text(campaign)
    cid = str(getattr(campaign, "id", "") or "")
    assets_text = "\n".join(asset_names(conn, cid)) if conn is not None and cid else ""

    if gambling_hit(own, skip_negated=True):
        return "gambling or betting"
    if extra_text and gambling_hit(extra_text, skip_negated=True):
        return "gambling or betting"
    if req_text and gambling_hit(_normalize_identifier_text(req_text), skip_negated=True):
        return "gambling or betting"
    if assets_text and gambling_hit(assets_text, skip_negated=False):
        return "gambling or betting"

    for name, rx in _COMPILED[1:]:
        if _hit(rx, own):
            return name
    if _hit(_SECOND_ACCOUNT, f"{own}\n{_strip_ban_sections(extra_text)}"):
        return "engagement from second accounts"
    return None


def legal(campaign: Any, extra_text: str = "") -> str | None:
    """The words in the brief or the full rules that make the clipper legally liable, else None."""
    return legal_words(f"{getattr(campaign, 'brief_text', '') or ''}\n{extra_text}")


def legal_words(text: str) -> str | None:
    m = _LEGAL.search(text or "")
    return " ".join(m.group(0).split())[:80] if m else None


def block(conn: sqlite3.Connection, campaign: Any, extra_text: str = "") -> str | None:
    """"not allowed: <why>", "owner only: logo could not be read or recognised (...)", or "owner only: legal terms (<words>)", else None."""
    cid = str(getattr(campaign, "id", "") or "")
    row = conn.execute("SELECT value FROM kv WHERE key=?", (f"{NEVER_PREFIX}{cid}",)).fetchone()
    if row is not None:
        return f"not allowed: {row[0]}"
    from . import campaignlogo
    logo_block = campaignlogo.campaign_refusal(conn, cid)
    if logo_block:
        return logo_block
    why = topic(campaign, extra_text, conn=conn)
    if why:
        return f"not allowed: {why}"
    logo_hold = campaignlogo.campaign_hold(conn, cid)
    if logo_hold:
        return logo_hold
    words = legal(campaign, extra_text)
    return f"owner only: legal terms ({words})" if words else None
