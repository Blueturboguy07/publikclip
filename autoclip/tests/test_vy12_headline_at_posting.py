"""VY12 (d) at posting time: an allowed recorded headline is posted, a missing or wrong one is refused
with "required on-screen hook:" before any browser opens.

Written from docs/INVARIANTS.md (VY12) and the public contract: `autoclip.post.post(cfg, platform,
account_id, video_path: str | Path, ...)`, the loop's posting pass, and the headline recorded as
"hook_overlay_text" in <clip name>.evidence.json. Only the browser and the network are faked: the
browser is `autoclip.post.browser.open_profile`, the one door to a signed-in profile; the network is
blocked by conftest and the public profile read is the suite's `public` fake.
"""
from __future__ import annotations

import json
from itertools import count
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st

from autoclip import loop
from autoclip import post as postmod
from autoclip.post import browser as browsermod
from conftest import MIDDAY, make_campaign
from loopkit import loop_accounts, neutralize_stages, pick_campaign, seed_ready_clip

SEED = 20261230
PREFIX = "required on-screen hook:"
HELD = "required hook held"

LINES = ["Wait until the end", "Nobody talks about this.", "¿Y ahora qué? Mira"]
PHRASE = "Kora Labs"
MODES = {
    "list": ('Use one of "' + '" / "'.join(LINES) + '".', LINES[0], "Wait until the end."),
    "phrase": (f'Show "{PHRASE}" in the first 3 seconds', f"How {PHRASE} ships daily", "How Kora ships daily"),
}
ACCOUNT = {"instagram": "ig1", "youtube": "yt1"}


class BrowserDoor:
    """Stands where the signed-in browser would be opened: counts the calls and goes no further."""

    def __init__(self, monkeypatch):
        self.opened: list[str] = []
        monkeypatch.setattr(browsermod, "open_profile", self._open)

    def _open(self, profile_dir, *a, **k):
        self.opened.append(str(profile_dir))
        raise RuntimeError("the test stops where the browser would open")


@pytest.fixture
def door(monkeypatch):
    return BrowserDoor(monkeypatch)


@pytest.fixture
def make_world(make_env, monkeypatch, public):
    public.result = False

    def _make():
        accounts = [{**a, "channel_id": "UCvy12HookTestChan001"} if a["platform"] == "youtube" else a
                    for a in loop_accounts()]
        env = make_env(accounts)
        neutralize_stages(monkeypatch)
        return env

    return _make


def campaign(env, mode, cid="vy12-posting"):
    on_screen = MODES[mode][0]
    c = make_campaign(
        id=cid, title="Generic Creator Campaign", platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0}, score_factors={"on_screen_text": on_screen},
        required_tags=["#promo", "#ad"], required_mentions=["@brand"],
    )
    pick_campaign(env, c, status="picked")
    return c


_serial = count(1)


# Places that are not the picture: allowed text standing there must never count as the headline.
PLACES = ["title", "caption", "hashtags", "file name"]


def add_clip(env, camp, platform, video: Path, headline: str | None, decoys: dict | None = None):
    """A ready clip on disk. `headline` None: no evidence file, so no headline was recorded.
    `decoys` replaces fields of the clip's row (title, caption_text, hashtags)."""
    n = next(_serial)
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + n.to_bytes(4, "big") + b"\x00" * 2048)
    shown = headline if headline else f"A line nobody recorded {n}"
    cid = seed_ready_clip(env, campaign_id=camp.id, path=video, platform=platform, hook=shown, title=shown,
                          candidates=["#podcast", "#startup", "#founder", "#business", "#mindset"])
    if decoys:
        row = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
        env.conn.execute("UPDATE clips SET json=? WHERE id=?",
                         (json.dumps({**row, **decoys}, ensure_ascii=False), cid))
        env.conn.commit()
    if headline is not None:
        video.with_suffix(".evidence.json").write_text(
            json.dumps({"clip_id": cid, "hook_overlay_text": headline}, ensure_ascii=False), encoding="utf-8")
    return cid


def row_decoys(places, allowed: str) -> dict:
    """The clip row fields that carry the allowed text for the places asked for."""
    fields = {"title": ("title", allowed), "caption": ("caption_text", allowed),
              "hashtags": ("hashtags", [f"#{allowed}", "#podcast"])}
    return dict(fields[p] for p in places if p in fields)


def held_reasons(env) -> list[str]:
    path = env.cfg.logs_dir / "loop.jsonl"
    found = []

    def walk(node):
        if isinstance(node, dict):
            if HELD in [v for v in node.values() if isinstance(v, str)]:
                found.append(json.dumps(node, ensure_ascii=False))
            for v in node.values():
                walk(v)

    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            walk(json.loads(line))
    return found


def counted_posts(env) -> list:
    return env.rows("SELECT * FROM posts WHERE status IN ('pending','submitted','published','unknown','lost') "
                    "OR posted_at IS NOT NULL")


# Clip file names as they occur in real folders: plain, with spaces, non-English letters, extra dots.
NAMES = ["clip-1.mp4", "my best clip (final).mp4", "Kaffee für Zoë.mp4", "ep.12.v2.cut.mp4",
         "日本語 の クリップ.mp4"]


@pytest.mark.parametrize("name", NAMES, ids=["plain", "spaces", "non-english", "dots", "japanese"])
@pytest.mark.parametrize("mode", ["list", "phrase"])
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_VY12_the_posting_pass_takes_a_clip_with_an_allowed_headline_to_the_browser(
        make_world, door, tmp_path, platform, mode, name):
    env = make_world()
    camp = campaign(env, mode)
    add_clip(env, camp, platform, tmp_path / "clips" / name, MODES[mode][1])

    events = loop.post_stage(env.conn, env.cfg, now=MIDDAY, account_id=ACCOUNT[platform])

    assert held_reasons(env) == [], "a clip with an allowed headline was held"
    assert len(door.opened) == 1, ("the clip never reached the browser", events,
                                   env.rows("SELECT status, error FROM posts"))


@pytest.mark.parametrize("fault", ["wrong", "not recorded", "empty"])
@pytest.mark.parametrize("mode", ["list", "phrase"])
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_VY12_the_posting_pass_refuses_a_wrong_or_missing_headline_before_any_browser(
        make_world, door, tmp_path, platform, mode, fault):
    env = make_world()
    camp = campaign(env, mode)
    headline = {"wrong": MODES[mode][2], "not recorded": None, "empty": ""}[fault]
    add_clip(env, camp, platform, tmp_path / "clips" / "a clip.v2.mp4", headline)

    loop.post_stage(env.conn, env.cfg, now=MIDDAY, account_id=ACCOUNT[platform])

    assert door.opened == []
    assert counted_posts(env) == []
    reasons = held_reasons(env)
    assert reasons, "the hold must be recorded"
    assert all(PREFIX in r for r in reasons), reasons


FAULTS = ["wrong", "not recorded", "empty"]


def faulty(mode, fault):
    return {"wrong": MODES[mode][2], "not recorded": None, "empty": ""}[fault]


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("mode", ["list", "phrase"])
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_VY12_allowed_text_off_the_picture_does_not_save_a_clip_in_the_posting_pass(
        make_world, door, tmp_path, platform, mode, place, fault):
    env = make_world()
    camp = campaign(env, mode)
    allowed = MODES[mode][1]
    video = tmp_path / "clips" / (f"{allowed}.mp4" if place == "file name" else "clip.mp4")
    cid = add_clip(env, camp, platform, video, faulty(mode, fault), row_decoys([place], allowed))
    there = str(video) if place == "file name" else env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0]
    assert allowed in there, "the allowed text is not where this case says it is"

    loop.post_stage(env.conn, env.cfg, now=MIDDAY, account_id=ACCOUNT[platform])

    assert door.opened == []
    assert counted_posts(env) == []
    reasons = held_reasons(env)
    assert reasons, "the hold must be recorded"
    assert all(PREFIX in r for r in reasons), reasons


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("mode", ["list", "phrase"])
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_VY12_allowed_text_off_the_picture_does_not_save_a_clip_at_post(
        make_world, door, tmp_path, platform, mode, place, fault):
    env = make_world()
    camp = campaign(env, mode)
    allowed = MODES[mode][1]
    video = tmp_path / "clips" / (f"{allowed}.mp4" if place == "file name" else "clip.mp4")
    cid = add_clip(env, camp, platform, video, faulty(mode, fault), row_decoys([place], allowed))

    result = _post(env, platform, cid, f"{cid}:{ACCOUNT[platform]}", video, places=[place], allowed=allowed)

    assert door.opened == []
    assert result.status == "failed_safe", result
    assert str(result.error or "").startswith(PREFIX), result.error


# ---------------------------------------------------------------------------
# Property: the path as text and as a path object give the same answer.
# ---------------------------------------------------------------------------
# No separators, no control characters, nothing Windows forbids in a file name.
_LETTERS = st.sampled_from(list("abcXYZ019 ._-()'&,#") + list("éüñßøçÅ") + list("日本語한글Жыαβ"))
_PART = st.text(_LETTERS, min_size=1, max_size=12).map(lambda s: s.strip(" .")).filter(bool)


def _post(env, platform, cid, key, video, places=(), allowed=""):
    """One call of the public post(), from a freshly claimed post row."""
    env.conn.execute("DELETE FROM posts WHERE idempotency_key=?", (key,))
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,'pending')",
        (cid, ACCOUNT[platform], platform, key))
    env.conn.commit()
    return postmod.post(
        cfg=env.cfg, platform=platform, account_id=ACCOUNT[platform], video_path=video,
        caption=(f"{allowed} " if "caption" in places else "Watch this ") + "@brand #promo #ad",
        hashtags=["#promo", "#ad"] + ([f"#{allowed}"] if "hashtags" in places else []),
        cover_path=None, idempotency_key=key)


@seed(SEED)
@settings(max_examples=120, deadline=None, database=None, suppress_health_check=list(HealthCheck))
@example(platform="instagram", mode="list", case="allowed", folder="my clips", stem="ep.1 für Zoë", places=set())
@example(platform="youtube", mode="phrase", case="allowed", folder="a.b c", stem="日本語.v2 cut", places=set())
@example(platform="instagram", mode="phrase", case="not recorded", folder="v", stem="a", places=set(PLACES))
@example(platform="youtube", mode="list", case="empty", folder="v", stem="a", places=set(PLACES))
@given(platform=st.sampled_from(["instagram", "youtube"]), mode=st.sampled_from(["list", "phrase"]),
       case=st.sampled_from(["allowed", "allowed", *FAULTS]), folder=_PART, stem=_PART,
       places=st.sets(st.sampled_from(PLACES)))
def test_property_VY12_text_path_and_path_object_get_the_same_answer(
        property_world, platform, mode, case, folder, stem, places):
    env, door, root = property_world
    camp_id = f"vy12-{mode}"
    camp = next(c for c in env.campaigns if c.id == camp_id)
    allowed = MODES[mode][1]
    headline = allowed if case == "allowed" else faulty(mode, case)
    n = next(_serial)
    named = f"{allowed} {stem}" if "file name" in places else stem
    video = root / str(n) / folder / f"{named}.mp4"
    cid = add_clip(env, camp, platform, video, headline, row_decoys(places, allowed))
    key = f"{cid}:{ACCOUNT[platform]}"

    answers = []
    for handed in (str(video), video):
        before = len(door.opened)
        result = _post(env, platform, cid, key, handed, places=places, allowed=allowed)
        answers.append((len(door.opened) - before, str(result.error or "").startswith(PREFIX), result.status,
                        result.error))

    assert answers[0] == answers[1], ("text and path object differ", str(video), answers)
    opened, refused, status, error = answers[0]
    if case == "allowed":
        assert (opened, refused) == (1, False), (str(video), answers[0])
    else:
        assert (opened, refused, status) == (0, True, "failed_safe"), (str(video), answers[0])


@pytest.fixture
def property_world(make_world, door, tmp_path):
    env = make_world()
    env.campaigns = [campaign(env, mode, cid=f"vy12-{mode}") for mode in ("list", "phrase")]
    return env, door, tmp_path / "v"
