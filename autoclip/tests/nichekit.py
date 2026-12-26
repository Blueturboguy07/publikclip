"""Helpers for the round 5 tests: real campaign titles from a live run, stage spies for the loop.

Accounts (the owner's live fleet): ig_gaming and yt_gaming ("gaming and esports"), ig_music and
yt_music ("music and podcasts"). Every campaign here lists instagram and youtube unless a test says
otherwise, so a platform mismatch never hides a niche result and the reverse.
"""
from __future__ import annotations

import inspect
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

from conftest import iso, make_campaign
from loopkit import _patch_everywhere, pick_campaign, seed_ready_clip, utcnow

GAMING_NICHE = "gaming and esports"
MUSIC_NICHE = "music and podcasts"
ACCOUNTS = {
    "ig_gaming": ("instagram", GAMING_NICHE),
    "yt_gaming": ("youtube", GAMING_NICHE),
    "ig_music": ("instagram", MUSIC_NICHE),
    "yt_music": ("youtube", MUSIC_NICHE),
}
GAMING_TAGS = ["#gaming", "#gameplay", "#esports", "#clutch", "#gamer"]
BOTH = ["instagram", "youtube"]

# key -> (title, kind, brief, lane)   lane None means outside every niche above
CAMPAIGNS = {
    "testmu": ("TestMu Conference 2026: Session Clips", "clipping",
               "Clip sessions from the TestMu Conference 2026: software testing talks, QA engineering "
               "and AI in test automation. Add captions and a hook.", None),
    "fxcity": ("FX.CITY Trading Platform Clips", "app_promo",
               "Promote FX.CITY, a forex trading platform. Show charts, trade setups and how to open "
               "an account.", None),
    "rivet": ("Rivet Live", "app_promo",
              "Rivet is a live video dating app. Show people meeting and matching on the app and tell "
              "viewers to download Rivet.", None),
    "ult": ("Ult", "app_promo",
            "Ult is a trading app for stocks and crypto. Show the app and portfolio gains and tell "
            "viewers to sign up.", None),
    "jamieson": ("Jamieson (ARTIST) Promo", "clipping",
                 "Clip Jamieson's new single and live performances for Reels and Shorts. Add captions "
                 "and tag the artist.", "music"),
    "ella": ("Ella Langley x Kameron Marlowe Clipping", "clipping",
             "Clip the Ella Langley and Kameron Marlowe country duet: the song, the music video and "
             "live performances.", "music"),
    "personal": ("It's Personal Podcast Clipping Campaign", "clipping",
                 "Clip the best moments, hot takes and guest stories from episodes of the It's "
                 "Personal podcast.", "music"),
    "bingeplay": ("BingePlay: Every Swipe Is a Playable Game", "app_promo",
                  "BingePlay turns every swipe into a playable game. Show the gameplay, a win and the "
                  "game in action, and tell gamers to try it.", "gaming"),
    "play3": ("PLAY3 Clipping [Roblox]", "clipping",
              "Clip Roblox gameplay and streamer moments for PLAY3: clutch plays, funny fails and big "
              "wins in the game.", "gaming"),
    "tungle": ("Tungle Launch Campaign", "app_promo",
               "Tungle is a new mobile game launching now. Show the gameplay, level ups and boss "
               "fights, and send gamers to download the game.", "gaming"),
}
OUT_KEYS = [k for k, v in CAMPAIGNS.items() if v[3] is None]
IN_KEYS = [k for k, v in CAMPAIGNS.items() if v[3] is not None]


def cid(key: str) -> str:
    return f"cr-{'out' if CAMPAIGNS[key][3] is None else 'in'}-{key}"


def fleet(lanes=("gaming", "music")) -> list[dict]:
    created = (utcnow() - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0)
    keep = {"gaming": GAMING_NICHE, "music": MUSIC_NICHE}
    return [{"id": a, "platform": p, "niche": n, "created_at": iso(created)}
            for a, (p, n) in ACCOUNTS.items() if n in {keep[x] for x in lanes}]


def youtube_only() -> list[dict]:
    return [a for a in fleet() if a["platform"] == "youtube"]


def campaign(key: str, score: float, platforms=None, cpm=None, **over):
    title, kind, brief, _lane = CAMPAIGNS[key]
    platforms = list(platforms or BOTH)
    c = make_campaign(
        id=cid(key), url=f"https://www.contentrewards.example/c/{cid(key)}", title=title, kind=kind,
        brief_text=brief, platforms=platforms,
        cpm_by_platform={p: (cpm if cpm is not None else 3.0) for p in platforms},
        required_tags=["#acme"], required_mentions=["@acmepod"], score=float(score), **over)
    return c


def pick(env, key: str, score: float, status="picked", **kw):
    c = pick_campaign(env, campaign(key, score, **kw), status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), c.id))
    env.conn.commit()
    return c


class Stages:
    """Records what the loop asks scout, fetch, clip and any join function to do. Nothing is real."""

    def __init__(self) -> None:
        self.calls: dict[str, list[str]] = {"scout": [], "fetch": [], "clip": [], "join": []}

    def text(self, stage: str) -> str:
        return "\n".join(self.calls[stage])

    def touched(self, campaign_id: str) -> list[str]:
        """Every stage (or the fake browser) that mentioned the campaign id or its page."""
        import conftest

        out = [s for s in self.calls if campaign_id in self.text(s)]
        if campaign_id in str(conftest._ROOT.mock_calls):
            out.append("browser")
        return out


def install_stages(monkeypatch) -> Stages:
    """Spy on scout.run, fetch.run, clip.run (all answer with nothing), track.run (no-op), and wrap
    every autoclip function with "join" in its name (it still runs, against the fake browser)."""
    import autoclip.clip as clipmod
    import autoclip.fetch as fetchmod
    import autoclip.loop  # noqa: F401  (bind everything the loop imports)
    import autoclip.scout as scoutmod
    import autoclip.submit  # noqa: F401
    import autoclip.track as trackmod

    stages = Stages()

    def spy(name, original):
        def run(*a, **k):
            stages.calls[name].append(repr((a[2:], k)))
            return []
        run.__name__ = f"spy_{name}"
        _patch_everywhere(monkeypatch, original, run)

    spy("scout", scoutmod.run)
    spy("fetch", fetchmod.run)
    spy("clip", clipmod.run)
    track_original = trackmod.run
    _patch_everywhere(monkeypatch, track_original, lambda *a, **k: None)
    monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)

    joiners = {}
    for name, mod in list(sys.modules.items()):
        if not name.startswith("autoclip") or mod is None:
            continue
        for attr, val in list(vars(mod).items()):
            if (inspect.isfunction(val) and "join" in attr.lower()
                    and str(getattr(val, "__module__", "")).startswith("autoclip")):
                joiners[id(val)] = val

    def wrap(original):
        def joined(*a, **k):
            stages.calls["join"].append(repr((a, k)))
            return original(*a, **k)
        return joined

    for original in joiners.values():
        _patch_everywhere(monkeypatch, original, wrap(original))
    return stages


def ready_clip(env, tmp_path: Path, name: str, campaign_id: str, platform: str, score: float,
               layers=("storyline_edit", "context_card")) -> Path:
    path = Path(tmp_path) / f"{campaign_id}-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    clip_id = seed_ready_clip(env, campaign_id=campaign_id, path=path, platform=platform,
                              hook="Nobody saw this ending coming at all", candidates=list(GAMING_TAGS))
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(score=float(score), originality=list(layers), best_platform=platform,
                   phash=f"ph-{campaign_id}-{name}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    env.conn.commit()
    return path
