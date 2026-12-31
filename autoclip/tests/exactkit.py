"""Helpers for the tests of the rules EC1 to EC5 (docs/INVARIANTS.md, "Exact captions and disclosure tags").

Built on unpaidkit's world: the bot's own code runs from the stages down to the two upload drivers, which are fake, so a
test reads the text the posting lane is given to type. The module under test is imported only when a test asks for it
(`ec()`), so every test of it fails on its own, for its own reason.
"""
from __future__ import annotations

import importlib
import json
import re
from datetime import timedelta

from unpaidkit import World, account

D = ("#ad", "#advertisement", "#sponsored")
DISCLOSURE = ["#Ad", "#Advertisement", "#Sponsored"]
MENTION = "@callofduty"
NICHE = "gaming"
SOURCE = ("You found something good. Then you hear footsteps. In @callofduty Modern Warfare 4 DMZ, dying means your "
          "gear stays behind, so every fight is a real decision. Do you push the 1v2 or head for the exfil?")
CAPTION = SOURCE + "\n\n#Ad\n#DMZ #MW4DMZ #ExtractionShooter"
TITLE = "Push the 1v2 or head for the exfil?"
PLATFORMS = ("instagram", "youtube")
ACCOUNT_OF = {"instagram": "ig1", "youtube": "yt1"}

HOOKS = (
    "One wrong door and the whole run is gone",
    "Nobody expected that last player in the bunker",
    "This extraction nearly cost the whole squad",
    "Two enemies and one bullet left",
    "The loot was right there before the shots",
    "Watch what happens at the helicopter",
)


def ec():
    """The module under test."""
    return importlib.import_module("autoclip.exactcaption")


def make_world(make_env, monkeypatch, tmp_path, *, niche: str = NICHE, name: str = "home") -> World:
    accounts = [account("ig1", "instagram", niche=niche), account("yt1", "youtube", niche=niche)]
    return World(make_env, monkeypatch, tmp_path, accounts, name=name)


def paid(w: World, name: str = "clip", platform: str = "instagram", *, tags=None, mentions=None, campaign=None,
         hook=None, **camp) -> str:
    """A ready paid clip of a campaign that (by default) requires @callofduty and the three disclosure tags."""
    n = len(w.names)
    kw = dict(title="Call of Duty Modern Warfare 4", brief_text="Clip the best DMZ gameplay moments.",
              required_tags=list(DISCLOSURE if tags is None else tags),
              required_mentions=list([MENTION] if mentions is None else mentions))
    kw.update(camp)
    return w.add_paid(name, platform, campaign=campaign or f"cod-{platform}", hook=hook or HOOKS[n % len(HOOKS)], **kw)


def camp_of(w: World, cid: str):
    from autoclip import db

    return db.get_campaign(w.conn, db.get_clip(w.conn, cid).campaign_id)


def change_campaign(w: World, cid: str, **fields) -> None:
    from autoclip import db

    camp = camp_of(w, cid)
    for k, v in fields.items():
        setattr(camp, k, v)
    db.save_campaign(w.conn, camp)
    stored = camp_of(w, cid)
    assert all(getattr(stored, k) == v for k, v in fields.items()), "the test could not change the campaign"


def post_until_tried(w: World, cid: str, *, hours: float = 30) -> list[dict]:
    """Posting passes every 20 minutes until the clip was handed to an upload driver."""
    end = w.now + timedelta(hours=hours)
    while w.now <= end and not w.tries(cid):
        w.tick(("post",))
        w.clock.advance(timedelta(minutes=20))
    return w.tries(cid)


def rows_of(conn) -> dict[str, list[str]]:
    """Every row of every table that holds one: what "changes nothing" is measured on."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    out = {}
    for t in names:
        rows = sorted(repr(tuple(r)) for r in conn.execute(f'SELECT * FROM "{t}"').fetchall())
        if rows and t != "sqlite_sequence":
            out[t] = rows
    return out


def logged(w: World, caplog=None) -> str:
    """Everything the bot wrote down about why: the event logs, python logging and the stored exclusion reasons."""
    parts = [p.read_text(encoding="utf-8", errors="replace") for p in sorted(w.cfg.logs_dir.glob("*.jsonl"))]
    if caplog is not None:
        parts.append(caplog.text)
    parts += [str(r[0]) for r in w.conn.execute("SELECT value FROM kv WHERE key LIKE 'exclude_reason:%'").fetchall()]
    return "\n".join(parts).lower()


def disclosures_in(text: str) -> list[str]:
    """Every disclosure hashtag in the text, whole, in the order written."""
    return [t for t in re.findall(r"#\w+", text) if t.lower() in D]


def has_tag(text: str, tag: str) -> bool:
    return tag.lstrip("#").lower() in [t[1:].lower() for t in re.findall(r"#\w+", text)]


# ---- EC5: the cases whose outputs were recorded from the code before the change ---------------------------------------

EC5_NICHES = ("podcasts", "gaming", "sports", "music live", "")
EC5_CAMPAIGNS = (
    dict(title="Clip the Daily Podcast", kind="clipping", brief_text="Clip the best moments of the podcast episode.",
         required_tags=[], required_mentions=[]),
    dict(title="Clip the Daily Podcast", kind="clipping", brief_text="Clip the best moments of the podcast episode.",
         required_tags=["#acme"], required_mentions=["@acmepod"]),
    dict(title="Call of Duty Modern Warfare 4", kind="clipping", brief_text="Clip the best DMZ gameplay moments.",
         required_tags=["#Ad"], required_mentions=["@callofduty"]),
    dict(title="Call of Duty Modern Warfare 4", kind="clipping", brief_text="Clip the best DMZ gameplay moments.",
         required_tags=["#cod", "#mw4", "#dmz", "#warzone", "#sponsored"], required_mentions=["@callofduty"]),
    dict(title="Call of Duty Modern Warfare 4", kind="clipping", brief_text="Clip the best DMZ gameplay moments.",
         required_tags=["#Ad", "#Adventure", "#Ads", "#AdvertisementAgency"], required_mentions=["@callofduty", "@activision"]),
    dict(title="Weekend football highlights", kind="clipping", brief_text="Clip the best goals of the match.",
         required_tags=["#matchday", "#Advertisement"], required_mentions=[]),
    dict(title="New single by Rae Holt", kind="music", brief_text="Use the chorus of the song.",
         required_tags=["#raeholt", "#ad", "#AD"], required_mentions=["@raeholt"]),
    dict(title="Founder stories interview", kind="clipping", brief_text="Clip the founder interview about startups.",
         required_tags=["#founderfm"], required_mentions=[]),
)
EC5_CLIPS = (
    dict(hook="He quit a six figure job for this one idea", candidates=["#podcast", "#startup", "#founder"]),
    dict(hook="Two enemies and one bullet left.", candidates=["#gaming", "#dmz", "#fyp", "#clutch", "#fps", "#gameplay"]),
    dict(hook="The streamer explains that the loot was never worth it and", candidates=[]),
    dict(hook="Nobody expected that last goal... @acmepod #acme", candidates=["#football", "#goals", "#viral"]),
    dict(hook="Is this the best chorus of the year?", candidates=["#music", "#newmusic", "#singer", "#chorus"]),
)


def ec5_cases() -> list[dict]:
    """Every case: platform x niche x campaign x clip. No case requires two different disclosure tags."""
    out = []
    for platform in PLATFORMS:
        for niche in EC5_NICHES:
            for i, camp in enumerate(EC5_CAMPAIGNS):
                for j, clip in enumerate(EC5_CLIPS):
                    out.append({"id": f"{platform}|{niche}|{i}|{j}", "platform": platform, "niche": niche,
                                "campaign": i, "clip": j})
    return out


def ec5_objects(case: dict, path: str = "/nonexistent/ec5.mp4"):
    from conftest import make_campaign

    from autoclip.types import ClipRecord

    camp = make_campaign(id="ec5", platforms=[case["platform"]], **EC5_CAMPAIGNS[case["campaign"]])
    spec = EC5_CLIPS[case["clip"]]
    clip = ClipRecord(id="7", campaign_id="ec5", source_sha256="s", path=path, duration_s=32.0,
                      caption_text=spec["hook"], hashtags=list(spec["candidates"]), title="A moment worth seeing")
    return clip, camp


def ec5_outputs(case: dict) -> dict:
    """What the bot writes for a case: the loop's caption, and the three texts the posting layer makes of it. Only the
    recorder (fixtures/record_exact_caption_ec5.py) may use this for expected values; the tests use it for actual ones."""
    from autoclip import loop
    from autoclip.post import captions

    clip, camp = ec5_objects(case)
    caption, tags, title = loop.build_caption(clip, camp, case["platform"], case["niche"], disclose=False)
    return {"caption": caption, "hashtags": list(tags), "title": title,
            "typed": captions.build_caption(caption, tags),
            "youtube_title": captions.youtube_title(caption),
            "youtube_description": captions.youtube_description(caption, tags)}
