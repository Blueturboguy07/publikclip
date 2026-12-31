"""Helpers for tests that drive the loop with fakes (no network, no real browser, no clock tricks).

Seams used (all public surface, see ASSUMPTIONS.md A15 to A19):
  * `autoclip.loop.run(cfg, once=True, ...)` and the CLI `autoclip.cli.main(["loop", "--once"])`;
  * `autoclip.post.post(...)` is replaced by a spy at the boundary where the caption and hashtags
    are handed over to the posting layer (the browser itself is the conftest tripwire, which
    cannot capture typed characters);
  * `autoclip.post.recheck_unknown(...)` is the profile reader; a fake profile can be swapped in.
Everything else the loop might run (scout, fetch, clip, track) is replaced by a no-op so no
network or subprocess is reachable (conftest guards would raise anyway).
"""
from __future__ import annotations

import inspect
import json
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import iso, make_campaign

HOOK = "He quit a six figure job for this one idea"
RECOVERED_URL = "https://www.instagram.com/reel/RECOVERED1/"


def utcnow() -> datetime:
    """The test's "now": the installed fake clock (a fixed midday instant, see conftest.MIDDAY) when
    there is one, the real wall clock otherwise."""
    from loopclock import active_clock

    clock = active_clock()
    return clock.now() if clock is not None else datetime.now(timezone.utc)


def loop_accounts(days_old: int = 12) -> list[dict]:
    created = (utcnow() - timedelta(days=days_old)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(created)},
        {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": iso(created)},
    ]


def neutralize_stages(monkeypatch) -> None:
    """Scout, fetch, clip and track are not under test here: make them no-ops."""
    for mod_name in ("autoclip.scout", "autoclip.fetch", "autoclip.clip", "autoclip.track"):
        try:
            mod = __import__(mod_name, fromlist=["run"])
        except ImportError:
            continue
        if hasattr(mod, "run"):
            monkeypatch.setattr(mod, "run", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)


def _patch_everywhere(monkeypatch, original, replacement) -> None:
    """Replace every `autoclip*` module attribute that is bound to `original`."""
    for name, mod in list(sys.modules.items()):
        if not name.startswith("autoclip") or mod is None:
            continue
        for attr, val in list(vars(mod).items()):
            if val is original:
                monkeypatch.setattr(mod, attr, replacement, raising=False)


def seed_ready_clip(env, *, campaign_id="cr-1", path: Path, platform="instagram",
                    hook=None, candidates=None, title="He quit a six figure job") -> int:
    """A clip row in status ready whose json carries the hook line and CANDIDATE topical tags.

    The caption is assembled at post time from the campaign rules (A15)."""
    cid = env.seed.clip(campaign_id, str(path))
    if hook is None:
        # A distinct hook line per clip (an account never repeats a hook it already posted): the real line plus
        # a per-clip word sequence that survives hook normalisation.
        hook = f"{HOOK} number{cid} variant{cid}"
    payload = {
        "id": cid, "campaign_id": campaign_id, "path": str(path), "duration_s": 32.0, "score": 80.0,
        "best_platform": platform, "originality": ["context_card"], "caption_preset": "bold",
        "card_style": "a", "phash": f"ph{cid}", "caption_text": hook,
        "hashtags": list(candidates if candidates is not None else
                         ["#podcast", "#startup", "#founder", "#entrepreneur", "#mindset"]),
        "title": title,
    }
    env.conn.execute("UPDATE clips SET json=?, status='ready' WHERE id=?", (json.dumps(payload), cid))
    env.conn.commit()
    return cid


def pick_campaign(env, campaign=None, status="picked"):
    c = campaign or make_campaign()
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=? WHERE id=?", (status, c.id))
    env.conn.commit()
    return c


class PostSpy:
    """Stands in for autoclip.post.post. Records every call. A call whose idempotency key is in
    `delegate_keys` goes to the real post() (which must never upload for an unknown key);
    any other call is recorded as a fresh upload and answered with a published result."""

    def __init__(self, real, delegate_keys=()):
        self.real = real
        self.delegate_keys = set(delegate_keys)
        self.calls: list[dict] = []
        self.delegated: list[str] = []

    def __call__(self, *a, **k):
        bound = inspect.signature(self.real).bind(*a, **k)
        bound.apply_defaults()
        args = dict(bound.arguments)
        if args["idempotency_key"] in self.delegate_keys:
            self.delegated.append(args["idempotency_key"])
            return self.real(*a, **k)
        self.calls.append(args)
        return self._fresh_published(args)

    def _fresh_published(self, args):
        from autoclip import db
        from autoclip.types import PostResult

        n = len(self.calls)
        url = f"https://www.instagram.com/reel/SPY{n}/" if args["platform"] == "instagram" \
            else f"https://www.youtube.com/shorts/spy{n}"
        with closing(db.connect(args["cfg"])) as conn:  # left open, Windows cannot delete the temporary folder
            clip = conn.execute("SELECT id FROM clips WHERE path=?", (str(args["video_path"]),)).fetchone()
            conn.execute(
                "INSERT OR IGNORE INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, "
                "post_id, verified_public, short_confirmed, evidence_dir, error, posted_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (clip[0] if clip else None, args["account_id"], args["platform"], args["idempotency_key"],
                 "published", url, f"SPY{n}", 1, 1, None, None, utcnow().isoformat()),
            )
            conn.commit()
        return PostResult(status="published", post_url=url, post_id=f"SPY{n}", verified_public=True,
                          short_confirmed=True, evidence_dir=None, error=None)

    def uploads_of(self, path) -> list[dict]:
        return [c for c in self.calls if str(c["video_path"]) == str(path)]


def install_post_spy(monkeypatch, delegate_keys=()) -> PostSpy:
    import autoclip.post as postmod

    spy = PostSpy(postmod.post, delegate_keys)
    _patch_everywhere(monkeypatch, postmod.post, spy)
    return spy


class RecheckSpy:
    """Fake profile reader. found=True makes the recheck find the post (row becomes published);
    found=False reads a profile without it; found=None delegates to the real reader (which, under
    the browser tripwire, sees an empty profile)."""

    def __init__(self, real, found):
        self.real = real
        self.found = found
        self.calls: list[str] = []

    def __call__(self, cfg, conn, idempotency_key, *a, **k):
        from autoclip.types import PostResult

        self.calls.append(idempotency_key)
        if self.found is None:
            return self.real(cfg, conn, idempotency_key, *a, **k)
        if not self.found:
            return PostResult(status="unknown", post_url=None, post_id=None, verified_public=False,
                              short_confirmed=False, evidence_dir=None, error="not found on profile")
        conn.execute(
            "UPDATE posts SET status='published', post_url=?, post_id=?, verified_public=1, "
            "short_confirmed=1, error=NULL WHERE idempotency_key=?",
            (RECOVERED_URL, "RECOVERED1", idempotency_key),
        )
        conn.commit()
        return PostResult(status="published", post_url=RECOVERED_URL, post_id="RECOVERED1",
                          verified_public=True, short_confirmed=True, evidence_dir=None, error=None)


def install_recheck(monkeypatch, found) -> RecheckSpy:
    import autoclip.post as postmod

    spy = RecheckSpy(postmod.recheck_unknown, found)
    _patch_everywhere(monkeypatch, postmod.recheck_unknown, spy)
    return spy


def run_loop_once(env, how="api") -> None:
    """One pass of the loop through the public API or the CLI. Crashes inside a stage are the
    loop's problem to survive; an exception that escapes is a test failure."""
    if how == "api":
        from autoclip import loop

        loop.run(env.cfg, once=True, sleep=lambda _s: None)
    else:
        from autoclip import cli

        cli.main(["loop", "--once"])
