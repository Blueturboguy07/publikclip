"""An account never repeats a hook line it already posted (ROUND-SPEC.md, HK1 to HK6).

Written strictly from ROUND-SPEC.md and the existing test helpers (never reading autoclip/src).

Public names under test: loop.HOOK_REPEAT_MIN_SIM, loop.hook_words(text) -> frozenset[str],
loop.same_hook(s, t) -> bool, plus the existing scan_clips, pick_clip, post_stage, no_clip_reason and the
remote post plan.

The hook of a clip in these tests is its first caption line. Clips carry a plain one line caption_text (the way
the existing loop tests seed them), so the stored hook and the hook rebuilt at post time agree.

Assumptions where the spec leaves detail open (marked ASSUMPTION where used):
  * The counter key a scan keeps for held clips is not named by the spec, so the "n held" wording is checked
    through no_clip_reason(account, stats of a real scan), the dry run reason and the remote post plan only.
  * A dry run with nothing postable answers action "skip" with the no_clip_reason text (as for the marketplace
    stop hold).
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import install_post_spy, neutralize_stages, pick_campaign
from test_remote import NOW, Desk
from test_remote_visibility import MUSIC_NICHE, plan_of
from test_selfheal_loop import install_submit

ACTIVE = {"instagram", "youtube"}
BOTH = ["instagram", "youtube"]
FAR_END = iso(NOW + timedelta(days=30))
EM_DASH = chr(0x2014)
HELD = "held: hook already posted"
RAN_OUT = "no ready clips left, clips ran out"

HOOK_LOST = "He lost $2M in one trade"
HOOK_LOST_NOISY = "he lost $2m in ONE trade!!"
HOOK_LOST_PARAPHRASE = "He lost 2M on a single trade"


def hadamard_hash(i: int) -> str:
    """64-bit hash of Walsh row i: any two distinct rows are exactly 32 bits apart (never a look-alike)."""
    assert 0 <= i < 64
    val = 0
    for j in range(64):
        if bin(i & j).count("1") % 2:
            val |= 1 << j
    return f"{val:016x}"


def cand_ids(cands) -> list[str]:
    out = []
    for c in cands:
        rec = next(x for x in (c if isinstance(c, (tuple, list)) else (c,)) if hasattr(x, "campaign_id"))
        out.append(str(rec.id))
    return out


def picked_clip_id(picked) -> str | None:
    if picked is None:
        return None
    items = picked if isinstance(picked, (tuple, list)) else (picked,)
    for x in items:
        if x is not None and hasattr(x, "campaign_id") and hasattr(x, "id"):
            return str(x.id)
    return None


class HookWorld:
    """Fleet with three Instagram podcast accounts (ig1, ig2, ig3) and one YouTube podcast account (yt1)."""

    def __init__(self, env, desk, tmp_path: Path) -> None:
        self.env = env
        self.desk = desk
        self.tmp = tmp_path
        self._row = 0
        self._clip_n = 0
        self.add_campaign("cr-pod", "Clip the Daily Podcast")

    def _next(self) -> int:
        self._row += 1
        return self._row

    def add_campaign(self, cid: str, title: str, *, platforms=None, status: str = "joined"):
        plats = list(BOTH if platforms is None else platforms)
        c = make_campaign(
            id=cid,
            url=f"https://www.contentrewards.example/c/{cid}",
            title=title,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
            ends_at=FAR_END,
        )
        pick_campaign(self.env, c, status=status)
        return c

    def add_clip(
        self,
        name: str,
        *,
        hook: str | None = None,
        score: float = 80.0,
        status: str = "ready",
        platform: str = "instagram",
        campaign_id: str = "cr-pod",
        create_file: bool = True,
        originality: list[str] | None = None,
        phash: str | None = None,
        source_sha256: str | None = None,
        segments: list[dict] | None = None,
        title: str = "He quit a six figure job",
        stored_text: str | None = None,
        evidence: dict | None = None,
    ) -> str:
        self._clip_n += 1
        n = self._clip_n
        sha = source_sha256 or f"{n:064x}"
        src_path = self.tmp / f"src-{sha[:12]}.mp4"
        if not src_path.exists():
            src_path.write_bytes(b"SOURCE-BYTES")
        self.env.conn.execute(
            "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, campaign_id, str(src_path), iso(NOW - timedelta(days=10))),
        )
        clip_id = f"clip-{n:04d}-{name}"
        path = self.tmp / f"{clip_id}.mp4"
        if create_file:
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        if hook is None:
            hook = f"opener{n} about topic{n} number{n} today{n}"
        payload = {
            "id": clip_id,
            "campaign_id": campaign_id,
            "source_sha256": sha,
            "path": str(path),
            "duration_s": 32.0,
            "score": float(score),
            "best_platform": platform,
            "originality": ["context_card"] if originality is None else list(originality),
            "caption_preset": "bold",
            "card_style": "a",
            "caption_text": hook if stored_text is None else stored_text,
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"],
            "title": title,
            "phash": hadamard_hash(n) if phash is None else phash,
            "segments": segments if segments is not None else [{"start": 100.0, "end": 140.0}],
        }
        if evidence is not None:
            path.with_suffix(".evidence.json").write_text(json.dumps(evidence))
        self.env.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, campaign_id, sha, str(path), json.dumps(payload), float(score), status,
             iso(NOW - timedelta(days=8))),
        )
        self.env.conn.commit()
        return clip_id

    def add_post(self, clip_id: str, *, account_id: str = "ig1", platform: str = "instagram",
                 status: str = "published", hours_ago: float = 48.0) -> int:
        n = self._next()
        when = NOW - timedelta(hours=hours_ago)
        url = f"https://www.instagram.com/reel/P{n}/" if status == "published" else None
        pid = self.env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (clip_id, account_id, platform, f"key-{clip_id}-{n}", status, url,
             f"P{n}" if status == "published" else None,
             1 if status == "published" else 0, 1 if status == "published" else 0, iso(when)),
        ).lastrowid
        self.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        self.env.conn.commit()
        return int(pid)

    def seed_post(self, name: str, hook: str, *, account_id: str = "ig1", platform: str = "instagram",
                  status: str = "published", hours_ago: float = 48.0, campaign_id: str = "cr-pod",
                  **clip_kw) -> str:
        cid = self.add_clip(name, hook=hook, status="posted", platform=platform, campaign_id=campaign_id, **clip_kw)
        self.add_post(cid, account_id=account_id, platform=platform, status=status, hours_ago=hours_ago)
        return cid

    def acct(self, account_id: str = "ig1"):
        return next(a for a in self.env.cfg.accounts if a.id == account_id)

    def scan(self, account_id: str = "ig1", *, mark: bool = False, now=NOW):
        from autoclip import loop

        return loop.scan_clips(self.env.conn, self.acct(account_id), now, None, set(ACTIVE), mark=mark)

    def pick(self, account_id: str = "ig1", *, now=NOW) -> str | None:
        from autoclip import loop

        return picked_clip_id(loop.pick_clip(self.env.conn, self.acct(account_id), now, None, set(ACTIVE)))

    def elig(self, account_id: str = "ig1") -> set[str]:
        return set(cand_ids(self.scan(account_id)[0]))

    def dry_stage(self, account_id: str = "ig1", *, now=NOW) -> dict:
        from autoclip import loop

        out = loop.post_stage(self.env.conn, self.env.cfg, now=now, account_id=account_id, dry_run=True)
        assert out, f"post_stage returned nothing for {account_id}"
        return out[0]

    def tick(self, now=NOW) -> dict:
        return self.desk.tick(now=now)

    def clip_status(self, clip_id: str) -> str:
        return self.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def clip_json(self, clip_id: str) -> dict:
        return json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])

    def clip_path(self, clip_id: str) -> Path:
        return Path(self.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0])

    def snapshot(self) -> dict:
        tables = ("clips", "posts", "submissions", "campaigns", "sources", "account_events")
        snap = {t: self.env.rows(f"SELECT * FROM {t} ORDER BY 1") for t in tables}
        snap["kv"] = [(k, v) for k, v in self.env.rows("SELECT key, value FROM kv ORDER BY key")
                      if not str(k).startswith("pacing:")]
        return snap

    def assert_held_untouched(self, clip_id: str) -> None:
        assert self.clip_status(clip_id) == "ready", "a held clip stays ready"
        assert not self.clip_json(clip_id).get("exclude_reason"), "a hold writes no exclude reason"
        assert self.clip_path(clip_id).exists(), "a held clip keeps its file"


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public):
    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig3", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": MUSIC_NICHE, "created_at": created},
    ]
    env = make_env(accounts)
    neutralize_stages(monkeypatch)
    return HookWorld(env, Desk(env, tmp_path, monkeypatch), tmp_path)


# ================================================================================================================
# The public predicate (definitions section)
# ================================================================================================================
def test_constant_is_point_eight(loop):
    assert loop.HOOK_REPEAT_MIN_SIM == 0.8


def test_hook_words_returns_a_frozenset(loop):
    assert isinstance(loop.hook_words("He lost $2M in one trade"), frozenset)
    assert isinstance(loop.hook_words(""), frozenset)


@pytest.mark.parametrize("text, expected", [
    (HOOK_LOST, {"he", "lost", "2m", "one", "trade"}),
    (HOOK_LOST_NOISY, {"he", "lost", "2m", "one", "trade"}),
    (HOOK_LOST_PARAPHRASE, {"he", "lost", "2m", "single", "trade"}),
    ("Insane clutch!", {"insane", "clutch"}),
    ("  INSANE   Clutch\t\n", {"insane", "clutch"}),
    ("Don't stop now", {"don't", "stop", "now"}),
    ("state-of-the-art play", {"state", "art", "play"}),
    ("under_score;semi:colon", {"under", "score", "semi", "colon"}),
    ("It was 2026", {"was", "2026"}),
    ("the a an and or to of in on for is it this that", set()),
    ("a b c 1 2 3 x", set()),
    ("!!! ??? ...", set()),
    ("", set()),
], ids=["lost", "lost_noisy", "lost_para", "insane", "spaces", "apostrophe", "hyphens", "punct_split",
        "digits", "only_stop_words", "only_single_chars", "only_punct", "empty"])
def test_hook_words_follows_the_definition(loop, text, expected):
    assert loop.hook_words(text) == frozenset(expected)


@pytest.mark.parametrize("s, t, expected", [
    # Expected examples
    (HOOK_LOST, HOOK_LOST_NOISY, True),
    (HOOK_LOST, HOOK_LOST_PARAPHRASE, False),
    ("Insane clutch", "Insane clutch!", True),
    ("Insane clutch", "Insane play", False),
    # equal word sets always match, even for a one word hook
    ("Clutch", "clutch!!!", True),
    ("Clutch", "Clutchy", False),
    # empty word sets never match, not even each other
    ("", "", False),
    ("This is it", "this is it", False),
    ("!!!", "!!!", False),
    ("", "Insane clutch", False),
    ("Insane clutch", "", False),
    # exact threshold: union 5, intersection 4 is 0.8 and matches
    ("alpha bravo charlie delta", "alpha bravo charlie delta echo", True),
    # union 4, intersection 3 is 0.75 and does not match
    ("alpha bravo charlie", "alpha bravo charlie delta", False),
    # union 9, intersection 7 is 0.777 and does not match
    ("alpha bravo charlie delta echo foxtrot golf hotel", "alpha bravo charlie delta echo foxtrot golf india", False),
    # union 10, intersection 8 is 0.8 and matches
    ("alpha bravo charlie delta echo foxtrot golf hotel", "alpha bravo charlie delta echo foxtrot golf hotel india juliet",
     True),
    # union 10, intersection 9 is 0.9 and matches
    ("alpha bravo charlie delta echo foxtrot golf hotel india", "alpha bravo charlie delta echo foxtrot golf hotel india juliet",
     True),
    # disjoint
    ("alpha bravo", "charlie delta", False),
    # stop words and case do not matter
    ("The alpha AND bravo of it", "alpha bravo", True),
], ids=["ex_lost_noisy", "ex_lost_para", "ex_insane_equal", "ex_insane_play", "one_word_equal", "one_word_differs",
        "empty_empty", "stop_stop", "punct_punct", "empty_a", "empty_b", "exactly_point_eight_5", "point_75",
        "point_777", "exactly_point_eight_10", "point_9", "disjoint", "stop_words_ignored"])
def test_same_hook_follows_the_definition(loop, s, t, expected):
    assert loop.same_hook(s, t) is expected
    assert loop.same_hook(t, s) is expected, "symmetric"


# ================================================================================================================
# HK1 Hold, with the Expected examples
# ================================================================================================================
def test_expected_noisy_repeat_is_held_for_the_account_that_posted_and_offered_to_another(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)

    assert world.pick("ig1") is None
    assert world.elig("ig1") == set()
    dry = world.dry_stage("ig1")
    assert dry["action"] != "would_post", dry
    world.assert_held_untouched(rep)

    # the same clip stays offerable to an account that never posted that hook
    assert world.pick("ig2") == rep
    assert rep in world.elig("ig2")
    assert str(world.dry_stage("ig2")["clip"]) == rep
    assert world.clip_status(rep) == "ready"


def test_expected_paraphrase_is_not_held(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    para = world.add_clip("para", hook=HOOK_LOST_PARAPHRASE, score=95.0)
    assert world.pick("ig1") == para
    assert str(world.dry_stage("ig1")["clip"]) == para


def test_expected_only_the_repeat_is_ready_account_posts_nothing_and_says_why(world, loop, monkeypatch):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)

    cands, stats = world.scan("ig1", mark=False)
    assert cands == []
    reason = loop.no_clip_reason(world.acct("ig1"), stats)
    assert "1 " + HELD in reason, reason
    assert not reason.startswith(RAN_OUT), reason
    assert EM_DASH not in reason

    dry = world.dry_stage("ig1")
    assert dry["action"] == "skip", dry
    assert "1 " + HELD in dry["reason"], dry["reason"]
    plan = plan_of(world.tick())["ig1"]
    assert plan["action"] == "skip" and "1 " + HELD in plan["reason"], plan

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)
    assert spy.calls == [], "nothing is uploaded for a hook repeat"
    world.assert_held_untouched(rep)


def test_expected_a_failed_earlier_post_with_that_hook_does_not_hold(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", status="failed", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") == rep
    assert str(world.dry_stage("ig1")["clip"]) == rep


@pytest.mark.parametrize("post_status", ["published", "unknown", "pending", "lost"])
def test_hk1_every_clip_blocking_post_status_holds(world, post_status):
    world.seed_post("past", HOOK_LOST, account_id="ig1", status=post_status, hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    other = world.add_clip("other", hook="Totally different opening about money", score=40.0)
    assert world.pick("ig1") == other
    assert rep not in world.elig("ig1")
    world.assert_held_untouched(rep)


@pytest.mark.parametrize("post_status", ["failed", "failed_safe", "blocked"])
def test_hk1_failed_posts_never_hold(world, post_status):
    world.seed_post("past", HOOK_LOST, account_id="ig1", status=post_status, hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") == rep


@pytest.mark.parametrize("past_hook, cand_hook", [
    ("Insane clutch", "Insane clutch!"),
    ("Insane clutch", "INSANE CLUTCH"),
    ("The insane clutch", "insane   clutch"),
    ("Why nobody tells you this about taxes in 2026", "why nobody tells you this about taxes, in 2026!"),
    ("alpha bravo charlie delta", "alpha bravo charlie delta echo"),
], ids=["two_word_punct", "two_word_case", "stop_word_spacing", "long_hook_noise", "exact_threshold_five"])
def test_hk1_repeats_by_the_definition_are_held(world, past_hook, cand_hook):
    world.seed_post("past", past_hook, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=cand_hook, score=95.0)
    assert world.pick("ig1") is None
    world.assert_held_untouched(rep)
    assert world.pick("ig2") == rep


@pytest.mark.parametrize("past_hook, cand_hook", [
    ("Insane clutch", "Insane play"),
    ("alpha bravo charlie", "alpha bravo charlie delta"),
    ("alpha bravo charlie delta echo foxtrot golf hotel", "alpha bravo charlie delta echo foxtrot golf india"),
    ("Clutch", "Clutchy"),
], ids=["two_word_differs", "point_75", "point_777", "one_word_differs"])
def test_hk1_near_misses_below_the_threshold_are_offered(world, past_hook, cand_hook):
    world.seed_post("past", past_hook, account_id="ig1", hours_ago=48)
    near = world.add_clip("near", hook=cand_hook, score=95.0)
    assert world.pick("ig1") == near


def test_hk1_a_hold_is_per_account_for_every_other_account(world):
    world.seed_post("past1", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.seed_post("past2", HOOK_LOST_NOISY, account_id="ig2", hours_ago=72)
    world.seed_post("past3", "A completely different story about cooking", account_id="ig3", hours_ago=72)
    rep = world.add_clip("repeat", hook="HE LOST $2M IN ONE TRADE", score=95.0)
    assert world.pick("ig1") is None
    assert world.pick("ig2") is None
    assert world.pick("ig3") == rep
    assert world.elig("ig3") == {rep}


def test_hk1_scan_with_mark_does_not_exclude_or_touch_a_held_clip(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 0, "a hook hold is not the duplicate rule"
    world.assert_held_untouched(rep)
    assert world.pick("ig2") == rep


def test_hk1_the_hold_lifts_for_good_once_the_repeat_is_posted_elsewhere_and_not_before(world):
    """A held clip is offered to ig2, ig2 posts it, ig1 never gets it (status posted), nothing breaks."""
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=96)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") is None
    world.add_post(rep, account_id="ig2", hours_ago=24)
    assert world.pick("ig1") is None
    assert world.pick("ig2") is None


# ================================================================================================================
# HK2 No fallback
# ================================================================================================================
def test_hk2_when_every_candidate_is_a_repeat_the_account_posts_nothing(world, loop, monkeypatch):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    r1 = world.add_clip("repeat1", hook=HOOK_LOST_NOISY, score=95.0)
    r2 = world.add_clip("repeat2", hook="He lost $2M, in one trade.", score=60.0)

    assert world.pick("ig1") is None
    assert world.elig("ig1") == set()
    dry = world.dry_stage("ig1")
    assert dry["action"] == "skip" and "2 " + HELD in dry["reason"], dry

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)
    assert spy.calls == []
    for cid in (r1, r2):
        world.assert_held_untouched(cid)


def test_hk2_contrast_a_lookalike_that_is_not_a_hook_repeat_is_still_the_fallback(world):
    """The look-alike rule falls back to a look-alike when it is all that is left; the hook rule must not."""
    past = world.seed_post("past", "First hook line about markets", account_id="ig1", hours_ago=48)
    pj = world.clip_json(past)
    look = world.add_clip("lookalike", hook="Second hook line about gardening", score=95.0, phash=pj["phash"],
                          source_sha256=pj["source_sha256"], segments=[{"start": 200.0, "end": 240.0}])
    assert world.pick("ig1") == look


# ================================================================================================================
# HK3 Fallthrough
# ================================================================================================================
def test_hk3_top_ranked_repeat_falls_through_to_the_next_clip(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    other = world.add_clip("other", hook="Nobody expected this ending", score=50.0)

    assert world.pick("ig1") == other
    assert str(world.dry_stage("ig1")["clip"]) == other
    assert str(plan_of(world.tick())["ig1"]["clip"]) == other
    world.assert_held_untouched(rep)


def test_hk3_real_pass_posts_exactly_one_clip_the_non_repeat_with_the_hook_as_first_caption_line(world, loop, monkeypatch):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    other_hook = "Nobody expected this ending"
    other = world.add_clip("other", hook=other_hook, score=50.0)

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)
    assert [str(c["video_path"]) for c in spy.calls] == [str(world.clip_path(other))]
    caption = str(spy.calls[0]["caption"])
    first_line = caption.splitlines()[0]
    assert first_line.startswith("#ad "), first_line
    assert caption.lower().split().count("#ad") == 1, caption
    hook_after_label = first_line[len("#ad "):]
    assert loop.hook_words(hook_after_label) == loop.hook_words(other_hook), first_line
    world.assert_held_untouched(rep)


def test_hk3_two_repeats_ranked_above_a_fresh_clip_the_fresh_clip_is_picked(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.add_clip("repeat1", hook=HOOK_LOST_NOISY, score=99.0)
    world.add_clip("repeat2", hook="he lost $2M in one trade", score=90.0)
    fresh = world.add_clip("fresh", hook="Fresh opening line here", score=10.0)
    assert world.pick("ig1") == fresh


def test_hk3_a_repeat_ranked_below_a_fresh_clip_changes_nothing(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=40.0)
    top = world.add_clip("top", hook="Fresh opening line here", score=90.0)
    assert world.pick("ig1") == top


def test_hk3_end_to_end_passes_post_fresh_clips_then_stop_at_the_repeat(world, loop, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    first = world.add_clip("first", hook="He lost $2M in one trade", score=99.0)
    rep = world.add_clip("repeat", hook="he lost $2m in ONE trade!!", score=95.0)
    third = world.add_clip("third", hook="A different story about winning big", score=50.0)

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)

    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(first))
    clock.advance(timedelta(days=1))
    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(third)), "the repeat of the first hook is skipped"
    clock.advance(timedelta(days=1))
    n_calls = len(spy.calls)
    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert len(spy.calls) == n_calls, "only the repeat is left: nothing is posted"
    world.assert_held_untouched(rep)
    res = world.dry_stage("ig1", now=clock.now())
    assert res["action"] == "skip" and "1 " + HELD in res["reason"], res
    # ig2 never posted that hook and still gets it
    assert world.pick("ig2", now=clock.now()) == rep


# ================================================================================================================
# HK4 Scope
# ================================================================================================================
def test_hk4_the_comparison_crosses_campaigns(world):
    world.add_campaign("cr-pod2", "Clip the Weekly Podcast")
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48, campaign_id="cr-pod2")
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0, campaign_id="cr-pod")
    assert world.pick("ig1") is None
    world.assert_held_untouched(rep)
    assert world.pick("ig2") == rep


def test_hk4_the_comparison_has_no_time_limit(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=24 * 400)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") is None
    world.assert_held_untouched(rep)


def test_hk4_the_comparison_looks_at_every_posted_clip_not_just_the_latest(world):
    world.seed_post("oldest", HOOK_LOST, account_id="ig1", hours_ago=24 * 30)
    for i, h in enumerate(["Second story about coffee", "Third story about trains", "Fourth story about birds",
                           "Fifth story about boats", "Sixth story about maps"]):
        world.seed_post(f"mid{i}", h, account_id="ig1", hours_ago=24 * (20 - 3 * i))
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") is None
    world.assert_held_untouched(rep)


@pytest.mark.parametrize("past_hook, cand_hook", [
    ("This is it", "this is it"),
    ("!!!", "!!!"),
    ("a b c", "A B C"),
    ("The", "the"),
], ids=["stop_words_only", "punctuation_only", "single_chars_only", "one_stop_word"])
def test_hk4_a_hook_without_words_is_never_held(world, loop, past_hook, cand_hook):
    assert loop.hook_words(past_hook) == frozenset() == loop.hook_words(cand_hook)
    world.seed_post("past", past_hook, account_id="ig1", hours_ago=48)
    cand = world.add_clip("cand", hook=cand_hook, score=95.0)
    assert world.pick("ig1") == cand
    assert str(world.dry_stage("ig1")["clip"]) == cand


# ================================================================================================================
# HK5 Visibility
# ================================================================================================================
@pytest.mark.parametrize("n", [1, 2, 3])
def test_hk5_reason_counts_the_clips_held_by_this_rule(world, loop, n):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    variants = [HOOK_LOST_NOISY, "he LOST $2m in one trade", "He lost $2M, in one trade."]
    for i in range(n):
        world.add_clip(f"repeat{i}", hook=variants[i], score=90.0 - i)
    _cands, stats = world.scan("ig1", mark=False)
    reason = loop.no_clip_reason(world.acct("ig1"), stats)
    assert f"{n} {HELD}" in reason, reason
    assert not reason.startswith(RAN_OUT)
    assert EM_DASH not in reason
    dry = world.dry_stage("ig1")
    assert dry["action"] == "skip" and f"{n} {HELD}" in dry["reason"], dry
    plan = plan_of(world.tick())["ig1"]
    assert plan["action"] == "skip" and f"{n} {HELD}" in plan["reason"], plan
    assert plan["clip"] == "" and plan["campaign"] == ""


def test_hk5_no_hold_no_wording(world, loop):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    _c, stats = world.scan("ig1", mark=False)
    assert HELD not in loop.no_clip_reason(world.acct("ig1"), stats)
    world.add_clip("fresh", hook="Something else entirely about cats", score=95.0)
    dry = world.dry_stage("ig1")
    assert dry["action"] == "would_post" and HELD not in str(dry.get("reason", ""))


def test_hk5_the_other_account_does_not_see_the_hold_in_its_plan(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    plan = plan_of(world.tick())
    assert plan["ig1"]["action"] == "skip" and "1 " + HELD in plan["ig1"]["reason"]
    assert plan["ig2"]["action"] == "would_post" and str(plan["ig2"]["clip"]) == rep
    assert HELD not in str(plan["ig2"].get("reason", ""))


def test_hk5_read_only_views_never_write(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    world.add_clip("fresh", hook="Something else entirely about cats", score=40.0)
    before = world.snapshot()
    world.scan("ig1", mark=False)
    world.pick("ig1")
    world.dry_stage("ig1")
    world.dry_stage("ig2")
    world.tick()
    world.tick(now=NOW + timedelta(minutes=5))
    assert world.snapshot() == before


# ================================================================================================================
# HK6 Unchanged
# ================================================================================================================
def test_hk6_without_a_repeat_the_order_is_the_existing_order(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    high = world.add_clip("high", hook="First fresh opener about space", score=90.0)
    world.add_clip("mid", hook="Second fresh opener about oceans", score=70.0)
    world.add_clip("low", hook="Third fresh opener about forests", score=50.0)
    assert world.pick("ig1") == high


def test_hk6_held_clips_do_not_change_the_order_of_the_rest(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.add_clip("rep-top", hook=HOOK_LOST_NOISY, score=99.0)
    high = world.add_clip("high", hook="First fresh opener about space", score=90.0)
    world.add_clip("rep-mid", hook="he lost $2m in one trade", score=80.0)
    mid = world.add_clip("mid", hook="Second fresh opener about oceans", score=70.0)
    assert world.pick("ig1") == high
    assert world.elig("ig1") == {high, mid}


def test_hk6_originality_order_before_five_posts_is_unchanged(world):
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    world.add_clip("rep", hook=HOOK_LOST_NOISY, score=99.0, originality=["storyline_edit", "context_card", "voiceover"])
    plain = world.add_clip("plain", hook="First fresh opener about space", score=90.0, originality=["context_card"])
    layered = world.add_clip("layered", hook="Second fresh opener about oceans", score=40.0,
                             originality=["storyline_edit", "context_card"])
    assert world.pick("ig1") == layered
    assert plain in world.elig("ig1")


def test_hk6_the_lookalike_spacing_rule_still_defers_a_lookalike_that_is_not_a_hook_repeat(world):
    past = world.seed_post("past", "First hook line about markets", account_id="ig1", hours_ago=48)
    pj = world.clip_json(past)
    look = world.add_clip("lookalike", hook="Second hook line about gardening", score=95.0, phash=pj["phash"],
                          source_sha256=pj["source_sha256"], segments=[{"start": 200.0, "end": 240.0}])
    other = world.add_clip("other", hook="Third hook line about planes", score=50.0)
    assert world.pick("ig1") == other
    assert world.clip_status(look) == "ready"


def test_hk6_the_existing_duplicate_exclusion_is_unchanged(world, loop):
    past = world.seed_post("past", "First hook line about markets", account_id="ig1", hours_ago=48)
    past_hash = world.clip_json(past)["phash"]
    dup = world.add_clip("dup", hook="Second hook line about gardening", score=95.0, phash=past_hash,
                         source_sha256="e" * 64)
    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(dup) == "excluded"
    reason = loop.no_clip_reason(world.acct("ig1"), stats)
    assert "duplicate" in reason.lower() and HELD not in reason


def test_hk6_an_account_with_no_posts_picks_as_before(world):
    top = world.add_clip("top", hook=HOOK_LOST, score=95.0)
    lower = world.add_clip("same-hook-lower", hook=HOOK_LOST_NOISY, score=50.0)
    assert world.pick("ig1") == top
    assert world.elig("ig1") == {top, lower}, "both are offered when nothing was posted"


def test_hk6_a_hook_repeat_between_two_ready_clips_is_not_a_repeat(world):
    """Two ready clips with the same hook are not 'posted': only Posted(a) holds, so both stay offered."""
    a = world.add_clip("a", hook=HOOK_LOST, score=95.0)
    b = world.add_clip("b", hook=HOOK_LOST_NOISY, score=50.0)
    assert world.elig("ig1") == {a, b}
    assert world.pick("ig1") == a


# ================================================================================================================
# HK7 Own hooks only (title fallback exempt) and Ruling 2 (music lines take part inside a window of 5 posts)
# ================================================================================================================
PLACEHOLDER = "Music moment: the most intense stretch of the song."
PLACEHOLDER_TITLE = "Music moment: the most intense stretch of the song"
TRACK_LABEL = "Nova Wolf \u00b7 Set Me Free"
LABEL_ALIKE = "Nova Wolf: Set Me Free!"
MUSIC_EVIDENCE = {"track_label": TRACK_LABEL, "hook_overlay_text": "", "mode": "music"}
MODE_ONLY_EVIDENCE = {"track_label": "", "hook_overlay_text": "", "mode": "music"}
TEMPLATE_LINE = "Wait until the bass hits"
POD_TITLE = "Clip the Daily Podcast"


def record(tmp_path: Path, *, caption_text: str, title: str, name: str = "rec", evidence: dict | None = None):
    from autoclip.types import ClipRecord

    path = tmp_path / f"{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)
    if evidence is not None:
        path.with_suffix(".evidence.json").write_text(json.dumps(evidence))
    return ClipRecord(id=name, campaign_id="cr-pod", source_sha256="s" * 8, path=str(path),
                      caption_text=caption_text, title=title, hashtags=["#podcast", "#startup", "#founder"])


@pytest.fixture
def pod_campaign():
    return make_campaign(id="cr-pod", title=POD_TITLE, platforms=BOTH, cpm_by_platform={p: 3.0 for p in BOTH},
                         ends_at=FAR_END)


def test_hk7_the_window_constant_is_five(loop):
    assert loop.HOOK_REPEAT_MUSIC_WINDOW == 5


def test_hk7_a_clip_with_its_own_line_has_kind_own(loop, tmp_path, pod_campaign):
    rec = record(tmp_path, caption_text="He lost $2M in one trade", title="He lost $2M")
    assert loop.hook_kind(rec, pod_campaign) == "own"


@pytest.mark.parametrize("caption_text, title", [
    ("", ""),
    ("   ", ""),
    (POD_TITLE, ""),
    ("clip the DAILY podcast!!", "something else"),
    ("The Clip the Daily Podcast", ""),
], ids=["no_line_no_title", "blank_line", "line_is_title", "line_is_title_noisy", "title_with_stop_word"])
def test_hk7_the_campaign_title_fallback_has_kind_fallback(loop, tmp_path, pod_campaign, caption_text, title):
    rec = record(tmp_path, caption_text=caption_text, title=title)
    assert loop.hook_kind(rec, pod_campaign) == "fallback"


@pytest.mark.parametrize("caption_text, title, evidence", [
    (PLACEHOLDER, PLACEHOLDER_TITLE, MUSIC_EVIDENCE),
    (PLACEHOLDER, PLACEHOLDER_TITLE, {"track_label": TRACK_LABEL}),
    ("", "", MUSIC_EVIDENCE),
    (TEMPLATE_LINE, TEMPLATE_LINE, MODE_ONLY_EVIDENCE),
], ids=["placeholder_with_label", "placeholder_label_only", "built_from_label", "template_line_in_music_mode"])
def test_hk7_music_lines_have_kind_music(loop, tmp_path, pod_campaign, caption_text, title, evidence):
    rec = record(tmp_path, caption_text=caption_text, title=title, evidence=evidence)
    assert loop.hook_kind(rec, pod_campaign) == "music"


def test_hk7_a_stored_music_placeholder_without_evidence_is_not_an_own_line(loop, tmp_path, pod_campaign):
    rec = record(tmp_path, caption_text=PLACEHOLDER, title=PLACEHOLDER_TITLE)
    assert loop.hook_kind(rec, pod_campaign) in ("music", "fallback")


def test_hk7_kind_is_a_plain_string_of_the_three_values(loop, tmp_path, pod_campaign):
    kinds = {loop.hook_kind(record(tmp_path, caption_text=t, title=ti, name=f"r{i}", evidence=ev), pod_campaign)
             for i, (t, ti, ev) in enumerate([("A real line here", "x", None), ("", "", None),
                                              (TEMPLATE_LINE, "", MODE_ONLY_EVIDENCE)])}
    assert kinds == {"own", "fallback", "music"}


# ---- title fallback: exempt on both sides
def test_hk7_fallback_candidate_is_offered_even_though_the_account_posted_the_same_line(world):
    world.seed_post("past", "", account_id="ig1", hours_ago=48, title="")
    cand = world.add_clip("cand", hook="", title="", score=95.0)
    assert world.pick("ig1") == cand
    assert str(world.dry_stage("ig1")["clip"]) == cand


def test_hk7_a_candidate_whose_line_is_the_campaign_title_is_offered_after_a_title_post(world):
    world.seed_post("past", POD_TITLE, account_id="ig1", hours_ago=48)
    cand = world.add_clip("cand", hook="clip the daily PODCAST!", score=95.0)
    assert world.pick("ig1") == cand


def test_hk7_a_fallback_prior_never_holds_a_candidate_with_the_same_words(world):
    world.seed_post("past", "", account_id="ig1", hours_ago=48, title="")
    cand = world.add_clip("cand", hook="Clip the Daily Podcast", score=95.0)
    assert world.pick("ig1") == cand


def test_hk7_title_fallback_posts_never_stop_an_account_after_one_post_per_campaign(world, loop, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    ids = [world.add_clip(f"fb{i}", hook="", title="", score=90.0 - i) for i in range(3)]
    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)
    for expected in ids:
        loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
        assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(expected))
        clock.advance(timedelta(days=1))


def test_hk7_a_real_prior_still_holds_a_candidate_next_to_fallback_clips(world):
    world.seed_post("fallback", "", account_id="ig1", hours_ago=96, title="")
    world.seed_post("past", HOOK_LOST, account_id="ig1", hours_ago=48)
    rep = world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert world.pick("ig1") is None
    world.assert_held_untouched(rep)


@pytest.fixture
def music_world(world, monkeypatch):
    """Ruling 2 tests music-mode clips, which compliance only permits on `kind='music'` campaigns."""
    from autoclip import db, requirements

    camp = db.get_campaign(world.env.conn, "cr-pod")
    camp.kind = "music"
    db.save_campaign(world.env.conn, camp, status="joined")
    orig_blocking = requirements.blocking
    monkeypatch.setattr(
        requirements,
        "blocking",
        lambda c, extra_text="", **kw: [k for k in orig_blocking(c, extra_text, **kw) if k != "music_campaign"],
    )
    return world

# ---- Ruling 2: music lines take part, inside a window of the 5 most recent posts
def _filler_posts(music_world, n: int, *, newest_hours: float = 24.0, step: float = 24.0, account_id: str = "ig1"):
    """n own-hook posts, each a distinct line, all newer than 48 hours or so; returns nothing."""
    for i in range(n):
        music_world.seed_post(f"fill{i}", f"Distinct filler story number{i} about topic{i}", account_id=account_id,
                        hours_ago=newest_hours + step * i)


def _music_prior(music_world, *, hours_ago: float, hook: str = TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE,
                 account_id: str = "ig1"):
    return music_world.seed_post("music-past", hook, account_id=account_id, hours_ago=hours_ago, evidence=evidence)


def test_ruling2_a_music_line_repeated_on_the_same_account_is_held(music_world):
    """The live case: template lines repeat across music mode clips."""
    _music_prior(music_world, hours_ago=48)
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    other = music_world.add_clip("other", hook="Another template line entirely", evidence=MODE_ONLY_EVIDENCE, score=40.0)
    assert music_world.pick("ig1") == other
    assert cand not in music_world.elig("ig1")
    music_world.assert_held_untouched(cand)
    assert music_world.pick("ig2") == cand


@pytest.mark.parametrize("newer_posts, held", [(0, True), (1, True), (3, True), (4, True), (5, False), (6, False)],
                         ids=lambda v: str(v))
def test_ruling2_window_boundary_same_line_at_position_five_holds_and_at_position_six_does_not(music_world, newer_posts, held):
    """The prior sits at position newer_posts + 1 among the account's posts (newest first)."""
    _music_prior(music_world, hours_ago=24 * 30)
    _filler_posts(music_world, newer_posts, newest_hours=24.0, step=24.0)
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    assert (cand not in music_world.elig("ig1")) is held
    if held:
        music_world.assert_held_untouched(cand)
    else:
        assert music_world.pick("ig1") == cand


def test_ruling2_the_window_counts_the_five_most_recent_posts_by_posted_time_not_insertion_order(music_world):
    """The music prior is inserted LAST but is the oldest: it is the 6th, so it does not hold."""
    _filler_posts(music_world, 5, newest_hours=24.0, step=24.0)
    _music_prior(music_world, hours_ago=24 * 30)
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    assert music_world.pick("ig1") == cand


def test_ruling2_the_window_counts_the_five_most_recent_posts_even_when_inserted_first(music_world):
    """The music prior is inserted FIRST but is the 5th newest: it holds."""
    _music_prior(music_world, hours_ago=24 * 5)
    _filler_posts(music_world, 4, newest_hours=24.0, step=24.0)
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    assert cand not in music_world.elig("ig1")


def test_ruling2_a_music_candidate_is_held_by_an_own_hook_prior_inside_the_window_only(music_world):
    music_world.seed_post("own-past", LABEL_ALIKE, account_id="ig1", hours_ago=24 * 30)
    cand = music_world.add_clip("cand", hook=PLACEHOLDER, title=PLACEHOLDER_TITLE, evidence=MUSIC_EVIDENCE, score=95.0)
    assert cand not in music_world.elig("ig1"), "position 1: held (any mode of the prior counts)"
    _filler_posts(music_world, 5, newest_hours=24.0, step=24.0)
    assert cand in music_world.elig("ig1"), "position 6: not held"


def test_ruling2_a_music_prior_older_than_the_window_never_holds_an_own_candidate(music_world):
    _music_prior(music_world, hours_ago=24 * 30, hook=PLACEHOLDER, evidence=MUSIC_EVIDENCE)
    _filler_posts(music_world, 5, newest_hours=24.0, step=24.0)
    cand = music_world.add_clip("cand", hook=LABEL_ALIKE, score=95.0)
    assert music_world.pick("ig1") == cand


@pytest.mark.parametrize("newer_posts", [0, 4, 5, 12])
def test_ruling2_an_own_hook_prior_holds_at_any_age(music_world, newer_posts):
    music_world.seed_post("own-past", HOOK_LOST, account_id="ig1", hours_ago=24 * 200)
    _filler_posts(music_world, newer_posts, newest_hours=24.0, step=24.0)
    rep = music_world.add_clip("repeat", hook=HOOK_LOST_NOISY, score=95.0)
    assert rep not in music_world.elig("ig1")
    music_world.assert_held_untouched(rep)


def test_ruling2_a_music_hold_is_per_account(music_world):
    _music_prior(music_world, hours_ago=48, account_id="ig1")
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    assert cand not in music_world.elig("ig1")
    assert cand in music_world.elig("ig2") and cand in music_world.elig("ig3")


def test_ruling2_music_lines_of_one_track_are_held_again_inside_the_window_and_free_after_it(music_world):
    """Same track label: a second clip of the track is held until five newer posts passed."""
    _music_prior(music_world, hours_ago=24 * 30, hook=PLACEHOLDER, evidence=MUSIC_EVIDENCE)
    cand = music_world.add_clip("cand", hook=PLACEHOLDER, title=PLACEHOLDER_TITLE, evidence=MUSIC_EVIDENCE, score=95.0)
    assert cand not in music_world.elig("ig1")
    _filler_posts(music_world, 5, newest_hours=24.0, step=24.0)
    assert cand in music_world.elig("ig1")


def test_ruling2_a_failed_music_post_never_holds_and_does_not_fill_the_window(music_world):
    music_world.seed_post("music-failed", TEMPLATE_LINE, account_id="ig1", status="failed", hours_ago=48,
                    evidence=MODE_ONLY_EVIDENCE)
    cand = music_world.add_clip("cand", hook=TEMPLATE_LINE, evidence=MODE_ONLY_EVIDENCE, score=95.0)
    assert cand in music_world.elig("ig1")
