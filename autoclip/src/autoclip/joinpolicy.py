"""What the owner never works for, whatever it pays, and rules only the owner can accept.

Two answers, both from text already stored (nothing here touches the network):
  topic(...)  a campaign that is about gambling, paid mystery packs, investments, politics or an unsupported health or
              money claim, or that asks for engagement from second accounts. Never joined or worked.
  legal(...)  rules that hold the clipper liable. Joining to read the rules is fine, but no work is done for the
              campaign and it is listed for the owner.
A judgement call no pattern can make is kept by hand under the kv key `never_join:<campaign id>` (value: the reason)."""
from __future__ import annotations

import re
import sqlite3
from typing import Any

NEVER_PREFIX = "never_join:"

_TOPICS: list[tuple[str, str]] = [
    ("gambling or betting", r"\b(?:gambling|casinos?|sportsbooks?|sports? betting|betting (?:app|site|tips?|picks?|odds)|"
                            r"place (?:a |your )?bets?|slots? (?:site|machine)s?|(?<!chat )roulette|polymarket|kalshi|(?:first[- ])?deposit bonus|prediction markets?)\b"),
    ("paid mystery packs", r"\b(?:mystery (?:pack|box)(?:es|s)?|(?:pack|case|box) opening site|rips? packs?|pack rips?|modo rips)\b"),
    ("shares or investments", r"\b(?:invest (?:in(?! (?:yourself|themselves|himself|herself|your|their|people)\b)|now|today)|investment (?:opportunity|platform|app)|buy (?:shares|stock)|"
                              r"stock(?:s)? (?:picks?|tips?)|pre-?ipo|reg(?:ulation)? (?:a\+?|cf)|(?:token|coin) (?:pre)?sale|memecoins?|meme coins?|"
                              r"crypto(?:currency)? (?:token|coin|project|exchange|trading)|forex|day ?trading|trading (?:signals?|bot|course))\b"),
    ("politics", r"\b(?:politics|political|politicians?|election|republicans?|democrats?|congress(?:man|woman)|senators?|"
                 r"maga|tucker carlson|left[- ]wing|right[- ]wing)\b"),
    ("health claims", r"\b(?:peptides?|weight[- ]loss|lose weight|fat[- ]burn\w*|testosterone|cures?|glp-?1|"
                      r"(?:boosts?|supports?|improves?) (?:your )?(?:immunity|immune system|metabolism|gut health|hormones?))\b"),
    ("money claims", r"\b(?:passive income|get rich|financial freedom|make \$ ?\d[\d,]* (?:a|per) (?:day|week|month)|quit your job)\b"),
]
_SECOND_ACCOUNT = re.compile(
    r"\b(?:second|2nd|alt|alternate|another|other|different|burner) accounts?\b[^.!?;\n]{0,60}\b(?:comments?|like|engage\w*|reply|replies)\b|"
    r"\b(?:comments?|like|engage\w*|reply|replies)\b[^.!?;\n]{0,60}\b(?:second|2nd|alt|alternate|another|different|burner) accounts?\b", re.I)
_LEGAL = re.compile(
    r"\bindemnif\w+|\bhold harmless\b|\blegally (?:binding|responsible|liable)\b|\bliquidated damages\b|\bbreach of contract\b|"
    r"\bgoverning law\b|\bbinding arbitration\b|\bwaives? (?:any|all) (?:rights?|claims?)\b|"
    r"\b(?:clippers?|creators?|participants?|you) (?:is|are|will be|shall be|may be|can be)(?: \w+){0,2} (?:liable|sued)\b|"
    r"\b(?:face|result in|lead to|pursue|take) (?:\w+ )?legal action\b", re.I)
_NEGATED = re.compile(r"(?:\bno|\bnot|\bnever|\bavoid|\bwithout|\bdon'?t|\bdo not|\bnon|\bfree of|\bban(?:ned)?|\bprohibited)\b[^.!?;\n]{0,60}$", re.I)
_COMPILED = [(name, re.compile(rx, re.I)) for name, rx in _TOPICS]


def _hit(rx: "re.Pattern[str]", text: str) -> bool:
    """`rx` is stated in `text` outside of a ban ("no politics, gambling or drugs" says the campaign is clean)."""
    return any(not _NEGATED.search(text[max(0, m.start() - 70):m.start()]) for m in rx.finditer(text))


def topic(campaign: Any, extra_text: str = "") -> str | None:
    """Why this campaign is never worked, else None. Topics are read from its own title and public brief: a rule page
    also lists what clips must not show."""
    own = f"{getattr(campaign, 'title', '') or ''}\n{getattr(campaign, 'brief_text', '') or ''}"
    for name, rx in _COMPILED:
        if _hit(rx, own):
            return name
    if _hit(_SECOND_ACCOUNT, f"{own}\n{extra_text}"):
        return "engagement from second accounts"
    return None


def legal(campaign: Any, extra_text: str = "") -> str | None:
    """The words in the brief or the full rules that make the clipper legally liable, else None."""
    return legal_words(f"{getattr(campaign, 'brief_text', '') or ''}\n{extra_text}")


def legal_words(text: str) -> str | None:
    m = _LEGAL.search(text or "")
    return " ".join(m.group(0).split())[:80] if m else None


def block(conn: sqlite3.Connection, campaign: Any, extra_text: str = "") -> str | None:
    """"not allowed: <why>" or "owner only: legal terms (<words>)", else None."""
    row = conn.execute("SELECT value FROM kv WHERE key=?", (f"{NEVER_PREFIX}{campaign.id}",)).fetchone()
    if row is not None:
        return f"not allowed: {row[0]}"
    why = topic(campaign, extra_text)
    if why:
        return f"not allowed: {why}"
    words = legal(campaign, extra_text)
    return f"owner only: legal terms ({words})" if words else None
