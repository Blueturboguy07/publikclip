"""Helpers for the real planned fleet: 2 Instagram and 2 YouTube accounts created the same day.

Accounts and niches (SPEC Addendum A, accounts.yaml `niche`):
  ig_a  instagram  "gaming and esports"          campaign cr-game-ig
  ig_b  instagram  "live shopping and sports"    campaign cr-shop-ig
  yt_a  youtube    "gaming"                      campaign cr-game-yt
  yt_b  youtube    "music and podcasts"          campaign cr-music-yt
Each campaign names its niche in title and brief (A29). Seams are the same as loopkit.py.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import PostSpy, _patch_everywhere, pick_campaign, run_loop_once, seed_ready_clip, utcnow

ONE = ["context_card"]
TWO = ["storyline_edit", "context_card"]
NEUTRAL_HOOK = "Nobody saw this ending coming at all"
_HOOK_SEQ = 0
HOOK_WORDS = {"nobody", "saw", "this", "ending", "coming", "all"}

GAMING = ["gaming", "esports", "gamer", "gameplay", "clutch", "streamer", "twitch", "fps"]
# Live shopping AND sports: either half is the account's own niche. The sports half also counts by its everyday tags,
# since a sports clip is topped up with sports tags, not live-shopping ones (test_announcer_titles_and_sports_tags.py).
SHOP = ["liveshopping", "shopping", "sports", "haul", "deals", "unboxing", "nba", "football",
        "sportshighlights", "gameday", "athletes", "basketball", "baseball", "soccer"]
MUSIC = ["music", "podcast", "podcasts", "livemusic", "songs", "interview", "newmusic", "concert", "hiphop"]

LANES = {
    "ig_a": dict(platform="instagram", niche="gaming and esports", campaign="cr-game-ig", vocab=GAMING),
    "ig_b": dict(platform="instagram", niche="live shopping and sports", campaign="cr-shop-ig", vocab=SHOP),
    "yt_a": dict(platform="youtube", niche="gaming", campaign="cr-game-yt", vocab=GAMING),
    "yt_b": dict(platform="youtube", niche="music and podcasts", campaign="cr-music-yt", vocab=MUSIC),
}
PAIRS = {"instagram": ("ig_a", "ig_b"), "youtube": ("yt_a", "yt_b")}
_TEXT = {
    "cr-game-ig": ("Clip the Esports and Gaming Streams", "clipping",
                   "Short highlights from gaming and esports streams: clutch plays and big moments."),
    "cr-shop-ig": ("Live Shopping and Sports Clips", "clipping",
                   "Best moments from live shopping streams and sports: hauls, deals and big plays."),
    "cr-game-yt": ("Gaming Highlights for Shorts", "clipping",
                   "Gaming highlights from creators: gameplay, clutch rounds and funny fails."),
    "cr-music-yt": ("Live Music and Podcast Clips", "clipping",
                    "Moments from live music sets and podcast episodes: songs, interviews and talk."),
}


def foreign(account: str) -> list[str]:
    own = set(LANES[account]["vocab"])
    return [t for v in (GAMING, SHOP, MUSIC) for t in v if t not in own]


def fleet_accounts(created=None, active_hours=None) -> list[dict]:
    if created is None:
        created = (utcnow() - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for acc_id, lane in LANES.items():
        a = {"id": acc_id, "platform": lane["platform"], "niche": lane["niche"], "created_at": iso(created)}
        if active_hours:
            a["active_hours"] = list(active_hours)
        out.append(a)
    return out


def pick_fleet(env) -> None:
    for cid, (title, kind, brief) in _TEXT.items():
        platform = "instagram" if cid.endswith("-ig") else "youtube"
        pick_campaign(env, make_campaign(
            id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=title, kind=kind,
            brief_text=brief, platforms=[platform], cpm_by_platform={platform: 3.0},
            required_tags=["#acme"], required_mentions=["@acmepod"]))


def ready(env, tmp_path: Path, name: str, account: str, score: float, layers, tags=None,
          hook: str | None = None, phash: str | None = None) -> Path:
    lane = LANES[account]
    if hook is None:
        # A distinct hook line per clip (an account never repeats a hook it already posted): the neutral line plus a
        # per-clip word sequence that survives hook normalisation. A test that needs identical lines passes `hook`.
        global _HOOK_SEQ
        _HOOK_SEQ += 1
        hook = f"{NEUTRAL_HOOK} number{_HOOK_SEQ} variant{_HOOK_SEQ}"
    path = Path(tmp_path) / f"{account}-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(env, campaign_id=lane["campaign"], path=path, platform=lane["platform"],
                          hook=hook, candidates=tags if tags is not None else list(f"#{t}" for t in lane["vocab"][:5]))
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload.update(score=float(score), originality=list(layers), phash=phash or f"ph-{account}-{name}",
                   best_platform=lane["platform"])
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), cid))
    env.conn.commit()
    return path


def prior_posts(env, tmp_path: Path, account: str, count: int) -> None:
    """`count` earlier published posts on the account, on different days, none of them today."""
    lane = LANES[account]
    for i in range(count):
        path = ready(env, tmp_path, f"old-{i}", account, 50, ONE)
        env.seed.post(account, utcnow() - timedelta(days=2 + i), platform=lane["platform"],
                      campaign_id=lane["campaign"], key=f"old-{account}-{i}", video_path=str(path))


def post_at(env, account: str, when, path: Path, key: str) -> None:
    lane = LANES[account]
    env.seed.post(account, when, platform=lane["platform"], campaign_id=lane["campaign"], key=key,
                  video_path=str(path))


class ClockedSpy(PostSpy):
    """Stamps posted_at with the movable clock (the stock spy uses the real one)."""

    clock: FakeClock

    def _fresh_published(self, args):
        result = super()._fresh_published(args)
        from autoclip import db

        conn = db.connect(args["cfg"])
        conn.execute("UPDATE posts SET posted_at=? WHERE idempotency_key=?",
                     (self.clock.now().isoformat(), args["idempotency_key"]))
        conn.commit()
        return result


def install_clocked_spy(monkeypatch, start) -> ClockedSpy:
    clock = FakeClock(start).install(monkeypatch)
    import autoclip.post as postmod

    spy = ClockedSpy(postmod.post)
    spy.clock = clock
    _patch_everywhere(monkeypatch, postmod.post, spy)
    return spy


def run_passes(env, monkeypatch, minutes: int = 240, step: int = 20) -> ClockedSpy:
    """Run the loop every `step` minutes of movable clock time for `minutes` minutes."""
    spy = install_clocked_spy(monkeypatch, utcnow())
    for _ in range(minutes // step + 1):
        run_loop_once(env)
        spy.clock.advance(timedelta(minutes=step))
    return spy


def first_by_account(spy) -> dict[str, str]:
    out: dict[str, str] = {}
    for c in spy.calls:
        out.setdefault(c["account_id"], str(c["video_path"]))
    return out
