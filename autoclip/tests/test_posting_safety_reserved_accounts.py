"""Posting safety rule PS5 (Reserved accounts).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS5) and public contracts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, config, db, loop, post, unpaid
from autoclip.post import browser, instagram, tiktok, youtube
from autoclip.types import ClipRecord
from conftest import install_accepting_campaign_status, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages

UTC = timezone.utc
START = datetime.now(UTC).replace(hour=15, minute=0, second=0, microsecond=0)
CH_YT1 = "UC" + "d" * 22
_ENV_N = 0

_WORDS = (
    "amber", "birch", "cedar", "dune", "ember", "frost", "grove", "haven",
    "ivory", "jasper", "kelp", "larch", "maple", "north", "olive", "pine",
    "quartz", "river", "slate", "thorn", "umber", "vale", "willow", "zenith",
)


def _phrase(cid: str) -> str:
    h = hashlib.sha256(cid.encode("utf-8")).digest()
    return " ".join(_WORDS[b % len(_WORDS)] for b in h[:5]).capitalize() + " clip"


def _accounts() -> list[dict[str, Any]]:
    created = iso(START - timedelta(days=15))
    return [
        {
            "id": "ig1",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_one",
            "profile_dir": "profiles/ig1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "ig2",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_two",
            "profile_dir": "profiles/ig2",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": "@yt_one",
            "channel_id": CH_YT1,
            "profile_dir": "profiles/yt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
    ]


class SpyDriver:
    def __init__(self, platform_of: Callable[[str], str]):
        self.platform_of = platform_of
        self.clicks: list[dict[str, Any]] = []
        self.before_gate: Callable[[dict[str, Any]], None] | None = None
        self._n = 0

    def _run(self, page: Any, platform: str, video: Path, mark_unknown: Callable[[], None]) -> browser.Outcome:
        info = {"account": page.account, "platform": platform, "video": Path(video), "clip_id": Path(video).stem}
        if self.before_gate is not None:
            self.before_gate(info)
        mark_unknown()
        self._n += 1
        code = f"RES{self._n:04d}XYZ"
        self.clicks.append({**info, "code": code})
        url = (
            f"https://www.instagram.com/reel/{code}/"
            if platform == "instagram"
            else f"https://www.youtube.com/shorts/{code}"
        )
        return browser.Outcome(post_id=code, post_url=url, notes=[])

    def install(self, monkeypatch) -> "SpyDriver":
        @contextlib.contextmanager
        def open_profile(profile_dir, **_k):
            acc = Path(profile_dir).name
            page = SimpleNamespace(
                account=acc,
                platform=self.platform_of(acc),
                url="",
                goto=lambda *a, **k: None,
                wait_for_timeout=lambda *_a: None,
            )
            yield SimpleNamespace(), page

        monkeypatch.setattr(browser, "open_profile", open_profile)
        monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
        monkeypatch.setattr(
            instagram,
            "upload_reel",
            lambda ctx, page, *, video, mark_unknown, **k: self._run(page, "instagram", video, mark_unknown),
        )
        monkeypatch.setattr(
            youtube,
            "upload_short",
            lambda ctx, page, *, video, mark_unknown, **k: self._run(page, "youtube", video, mark_unknown),
        )
        monkeypatch.setattr(
            tiktok,
            "upload_video",
            lambda ctx, page, *, video_path, mark_unknown=None, **k: self._run(
                page, "tiktok", Path(video_path), mark_unknown or (lambda: None)
            ),
        )
        monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
        monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))
        return self


def _build_env(make_env, monkeypatch, *, start: datetime = START):
    global _ENV_N
    _ENV_N += 1
    clock = FakeClock(start)
    clock.install(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    e = make_env(accounts=[], home_name=f"ps5-{_ENV_N}")
    raw = _accounts()
    for a in raw:
        d = e.home / a["profile_dir"] / "Default"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Preferences").write_text("{}", encoding="utf-8")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": raw}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)

    camp = make_campaign(
        id="cr-ps5",
        title="Reserved Account Campaign",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        ends_at="2030-06-30T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(e.conn, camp, status="joined")
    install_accepting_campaign_status(monkeypatch)
    neutralize_stages(monkeypatch)

    plat_map = {a["id"]: a["platform"] for a in raw}
    driver = SpyDriver(lambda aid: plat_map.get(aid, "instagram")).install(monkeypatch)
    return e, clock, driver


def _seed_clip(e, cid: str, *, platform: str = "instagram", score: float = 85.0) -> Path:
    p = e.home / "clips" / "cr-ps5" / f"{cid}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode("utf-8") * 40)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    p.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Info", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id=cid,
        campaign_id="cr-ps5",
        source_sha256=f"src-{cid}",
        path=str(p),
        duration_s=24.0,
        score=score,
        best_platform=platform,
        originality=["card"],
        caption_preset="clean",
        card_style="dark",
        phash=digest[:16],
        caption_text=f"{_phrase(cid)} #ad",
        hashtags=["#ad", "#podcast"],
        title=_phrase(cid),
    )
    db.save_clip(e.conn, rec, status="ready")
    return p


def _edit_accounts(home: Path, mutate: Callable[[list[dict[str, Any]]], None]) -> None:
    p = home / "accounts.yaml"
    doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    mutate(doc["accounts"])
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _stored_clip(home: Path, cid: str) -> dict[str, Any] | None:
    st_out = appbridge.dispatch(config.load(home), ["status"])
    assert st_out["ok"] is True, st_out
    for item in st_out.get("desk", {}).get("stored_clips") or []:
        if item.get("clip_id") == cid:
            return item
    return None


# ---------------------------------------------------------------------------
# PS5: Precedence and post_next updates
# ---------------------------------------------------------------------------


def test_ps5_post_next_specific_and_wildcard_and_latest_choice_wins(make_env, monkeypatch):
    e, clock, driver = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-res1", score=95.0)
    _seed_clip(e, "c-res2", score=80.0)

    # Reserve c-res1 for ig2 via bridge.
    r1 = appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-res1", "--action", "post_next", "--account", "ig2"])
    assert r1["ok"] is True, r1
    assert db.kv_get(e.conn, "post_reserved:c-res1") == "ig2"

    # Selecting another clip c-res2 for ig2 updates ig2's priority, leaving c-res1's reservation intact!
    r2 = appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-res2", "--action", "post_next", "--account", "ig2"])
    assert r2["ok"] is True, r2
    assert db.kv_get(e.conn, "post_reserved:c-res1") == "ig2", "PS5: second post_next cleared first clip's reservation"
    assert db.kv_get(e.conn, "post_reserved:c-res2") == "ig2"

    # ig1 cannot pick either c-res1 or c-res2 (both reserved for ig2).
    assert loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now()) is None
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1")
    assert driver.clicks == []

    # Switching c-res1 to wildcard via --account any / * / omitted lets ig1 post it.
    for arg_set in (
        ["clip-set", "--id", "c-res1", "--action", "post_next", "--account", "any"],
        ["clip-set", "--id", "c-res1", "--action", "post_next", "--account", "*"],
        ["clip-set", "--id", "c-res1", "--action", "post_next"],
    ):
        r = appbridge.dispatch(e.cfg, arg_set)
        assert r["ok"] is True, r
        assert db.kv_get(e.conn, "post_reserved:c-res1") == "*"

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1")
    assert len(driver.clicks) == 1
    assert driver.clicks[0]["account"] == "ig1"
    assert driver.clicks[0]["clip_id"] == "c-res1"


def test_ps5_precedence_post_reserved_over_legacy_post_next_over_clip_queue(make_env, monkeypatch):
    e, clock, driver = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-prec", score=95.0)

    # 3rd precedence: clip_queue:<id> alone restricts to ig2.
    db.kv_set(e.conn, "clip_queue:c-prec", json.dumps({"account": "ig2"}))
    assert loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now()) is None
    assert loop.pick_clip(e.conn, e.cfg.account("ig2"), clock.now())[0].id == "c-prec"

    # 2nd precedence: single legacy post_next:ig1 overrides clip_queue:ig2.
    db.kv_set(e.conn, "post_next:ig1", "c-prec")
    assert loop.pick_clip(e.conn, e.cfg.account("ig2"), clock.now()) is None
    assert loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now())[0].id == "c-prec"

    # 1st precedence: post_reserved:<id> overrides legacy post_next AND clip_queue.
    db.kv_set(e.conn, "post_reserved:c-prec", "ig2")
    assert loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now()) is None
    assert loop.pick_clip(e.conn, e.cfg.account("ig2"), clock.now())[0].id == "c-prec"


def test_ps5_conflicting_legacy_post_next_holds_clip_for_requeueing(make_env, monkeypatch):
    e, clock, driver = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-conflict", score=95.0)
    _seed_clip(e, "c-other", score=75.0)

    # Conflicting legacy specific choices (no post_reserved:<id>): holds c-conflict for re-queueing.
    db.kv_set(e.conn, "post_next:ig1", "c-conflict")
    db.kv_set(e.conn, "post_next:ig2", "c-conflict")

    # Neither ig1 nor ig2 may pick or claim c-conflict.
    assert loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now())[0].id == "c-other"
    assert loop.pick_clip(e.conn, e.cfg.account("ig2"), clock.now())[0].id == "c-other"

    r_now = appbridge.dispatch(e.cfg, ["post-now", "--clip", "c-conflict", "--account", "ig1"])
    assert r_now["ok"] is False and r_now["outcome"] == "not_posted"
    assert driver.clicks == []

    # Reported as held in status.desk.stored_clips with a reason.
    sc = _stored_clip(e.home, "c-conflict")
    assert sc is not None and sc["state"] == "held" and sc.get("why"), sc


# ---------------------------------------------------------------------------
# PS5: Enforcement at claim AND mid-upload publish gate
# ---------------------------------------------------------------------------


def test_ps5_enforced_at_claim_and_at_publish_gate_mid_upload(make_env, monkeypatch):
    e, clock, driver = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-gate", score=95.0)

    # 1. At claim: reserved for ig2 -> post-now on ig1 refuses cleanly with zero clicks.
    appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-gate", "--action", "post_next", "--account", "ig2"])
    res = appbridge.dispatch(e.cfg, ["post-now", "--clip", "c-gate", "--account", "ig1"])
    assert res["ok"] is False and res["outcome"] == "not_posted"
    assert driver.clicks == []

    # 2. At publish gate: initially reserved for ig1, then re-reserved to ig2 MID-UPLOAD!
    appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-gate", "--action", "post_next", "--account", "ig1"])

    def reassign_mid_upload(_info):
        c2 = db.connect(e.cfg)
        try:
            db.kv_set(c2, "post_reserved:c-gate", "ig2")
        finally:
            c2.close()

    driver.before_gate = reassign_mid_upload
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-gate")
    assert driver.clicks == [], "PS5: publish gate clicked even after reservation moved to ig2 mid-upload"
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-gate'").fetchone()[0] == "ready"

    # Now ig2 can post it cleanly.
    driver.before_gate = None
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig2", clip_id="c-gate")
    assert len(driver.clicks) == 1
    assert driver.clicks[0]["account"] == "ig2"


# ---------------------------------------------------------------------------
# PS5: Unavailable / gone / ineligible reserved account -> held, never stolen, siblings continue
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unavail", ["removed", "inactive", "posting_off", "blocked", "wrong_platform"])
def test_ps5_unavailable_reserved_account_keeps_clip_held_never_hands_to_other_account(
    make_env, monkeypatch, unavail
):
    e, clock, driver = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-pinned", platform="instagram", score=98.0)
    _seed_clip(e, "c-free", platform="instagram", score=72.0)

    if unavail == "wrong_platform":
        # Campaign supports instagram only here; reserve clip for yt1 (ineligible platform).
        camp_ig_only = make_campaign(
            id="cr-ig-only",
            title="IG Only",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 3.0},
            ends_at="2030-06-30T00:00:00+00:00",
            required_tags=[],
            required_mentions=[],
        )
        db.save_campaign(e.conn, camp_ig_only, status="joined")
        e.conn.execute("UPDATE clips SET campaign_id='cr-ig-only' WHERE id='c-pinned'")
        e.conn.commit()
        db.kv_set(e.conn, "post_reserved:c-pinned", "yt1")
    else:
        appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-pinned", "--action", "post_next", "--account", "ig2"])
        if unavail == "removed":
            _edit_accounts(e.home, lambda accts: [accts.remove(a) for a in list(accts) if a["id"] == "ig2"])
        elif unavail == "inactive":
            _edit_accounts(e.home, lambda accts: [a.update(active=False) for a in accts if a["id"] == "ig2"])
        elif unavail == "posting_off":
            _edit_accounts(e.home, lambda accts: [a.update(posting=False) for a in accts if a["id"] == "ig2"])
        elif unavail == "blocked":
            db.record_event(e.conn, "ig2", "captcha", "blocked", ts=datetime.now(UTC) - timedelta(minutes=5))

    e.cfg = config.load(e.home)

    # Status reports c-pinned as held with a reason!
    sc = _stored_clip(e.home, "c-pinned")
    assert sc is not None, f"c-pinned missing from stored_clips for {unavail}"
    assert sc["state"] == "held", f"PS5 ({unavail}): expected state='held', got {sc!r}"
    assert sc.get("why"), f"PS5 ({unavail}): missing why reason in {sc!r}"

    # Running loop on ig1 posts c-free, NEVER steals c-pinned!
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1")
    assert len(driver.clicks) == 1
    assert driver.clicks[0]["clip_id"] == "c-free", f"PS5: ig1 stole reserved clip c-pinned ({unavail})"
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-pinned'").fetchone()[0] == "ready"


# ---------------------------------------------------------------------------
# PS5: Intrinsic ownership (UC2 unpaid clip) cannot be bypassed by post_reserved="*"
# ---------------------------------------------------------------------------


def test_ps5_wildcard_reservation_never_bypasses_uc2_unpaid_account_binding(make_env, monkeypatch):
    e, clock, driver = _build_env(make_env, monkeypatch)
    src = e.home / "own.mp4"
    src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"ownclip" * 50)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    src.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Own info", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    lic = "Footage: Open Table by Rae Holt, CC BY 4.0, https://example.org/open-table"
    rec = unpaid.add(
        e.conn,
        e.cfg,
        "own-ig2",
        src,
        "ig2",
        f"Own kitchen story.\n\n{lic}",
        ["#cooking"],
        "Own kitchen story",
        sha256=digest,
        licence=lic,
        layers=[{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Own info", "adds_info": True}],
        duration_s=24.0,
    )
    # Try to force wildcard or ig1 reservation on ig2's unpaid clip.
    db.kv_set(e.conn, f"post_reserved:{rec.id}", "*")
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1")
    assert driver.clicks == [], "PS5/UC2: wildcard reservation leaked ig2's unpaid clip to ig1"

    db.kv_set(e.conn, f"post_reserved:{rec.id}", "ig1")
    r_now = appbridge.dispatch(e.cfg, ["post-now", "--clip", rec.id, "--account", "ig1"])
    assert r_now["ok"] is False and r_now["outcome"] == "not_posted"
    assert driver.clicks == []


# ---------------------------------------------------------------------------
# PS5: Seeded Hypothesis reservation state machine
# ---------------------------------------------------------------------------


@seed(2026122805)
@settings(max_examples=10, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("reserve"), st.sampled_from(["c1", "c2"]), st.sampled_from(["ig1", "ig2", "any", "*"])),
            st.tuples(st.just("toggle_ig2"), st.booleans()),
            st.tuples(st.just("try_post"), st.sampled_from(["ig1", "ig2"])),
        ),
        min_size=2,
        max_size=10,
    )
)
def test_ps5_reservation_state_machine(make_env, monkeypatch, ops):
    with monkeypatch.context() as mp:
        e, clock, driver = _build_env(make_env, mp)
        try:
            _seed_clip(e, "c1", score=95.0)
            _seed_clip(e, "c2", score=80.0)
            reserved: dict[str, str | None] = {"c1": None, "c2": None}
            posted: set[str] = set()

            for op in ops:
                kind = op[0]
                if kind == "reserve":
                    _, cid, target = op
                    if cid not in posted:
                        r = appbridge.dispatch(
                            config.load(e.home),
                            ["clip-set", "--id", cid, "--action", "post_next", "--account", target],
                        )
                        assert r["ok"] is True, r
                        reserved[cid] = "*" if target in ("any", "*") else target
                elif kind == "toggle_ig2":
                    _, posting_on = op
                    _edit_accounts(
                        e.home, lambda accts: [a.update(posting=posting_on) for a in accts if a["id"] == "ig2"]
                    )
                elif kind == "try_post":
                    _, aid = op
                    before_n = len(driver.clicks)
                    clock.advance(timedelta(days=1))
                    loop.post_stage(e.conn, config.load(e.home), now=clock.now(), account_id=aid)
                    for clk in driver.clicks[before_n:]:
                        cid = clk["clip_id"]
                        posted.add(cid)
                        want = reserved[cid]
                        if want not in (None, "*"):
                            assert clk["account"] == want, (
                                f"PS5 violation: {cid} reserved for {want!r} posted on {clk['account']!r}"
                            )
        finally:
            e.conn.close()
