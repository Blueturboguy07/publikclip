"""Hypothesis property tests for Fair rules and marketplace choice (FR1 to FR8 in docs/INVARIANTS.md).

Fixed seed via settings(derandomize=True). Written strictly from the specification and public signatures.
"""
from __future__ import annotations

import json
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import appbridge, db, fairrules, loop, memberrules, track
from autoclip.config import Config
from autoclip.scout import scoring
from autoclip.submit import vyro as submit_vyro_mod
from conftest import iso, make_campaign
from loopkit import loop_accounts, seed_ready_clip

USES_MEMBER_RULES = True

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
NOW_ISO = iso(NOW)
FAR = "2029-06-30T00:00:00+00:00"
CLEAN_BASE = "Clip the best moments from the podcast stream and add clear captions."
MEMBER_CLEAN = "Post original clips from the approved footage folder and submit within 30 minutes."

PROP = settings(
    derandomize=True,
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

# ---------------------------------------------------------------------------
# Realistic brand rule-text generators for FR1
# ---------------------------------------------------------------------------

_RATES = st.sampled_from(["0.1", "0.2", "0.20", "0.25", "0.5", "0.75", "0.8", "1", "1.0", "1.5", "2", "3.5", "5", "10"])
_AUD_PCTS = st.sampled_from(["30", "40", "50", "60", "70", "75", "80"])
_CASE = st.sampled_from(["orig", "upper", "lower", "title"])
_BULLET = st.sampled_from(["", "- ", "* ", "• ", "1. "])
_WRAP = st.sampled_from(["plain", "p", "li", "strong", "div_br"])
_SEP = st.sampled_from(["\n", "\r\n", "\n\n", "  "])


def _apply_style(text: str, case: str, bullet: str, wrap: str) -> str:
    if case == "upper":
        text = text.upper()
    elif case == "lower":
        text = text.lower()
    elif case == "title":
        text = text.title()
    text = f"{bullet}{text}"
    if wrap == "p":
        return f"<p>{text}</p>"
    if wrap == "li":
        return f"<ul><li>{text}</li></ul>"
    if wrap == "strong":
        return f"<strong>{text}</strong>"
    if wrap == "div_br":
        return f"<div>{text}<br/></div>"
    return text


_ENG_MIN_TPLS = st.sampled_from([
    "ALL CLIPS MUST REACH MINIMUM {r}% Engagement to be Approved",
    "Minimum engagement: {r}% engagement or higher is always required for approval",
    "Keep at least a {r}% engagement rate.",
    "Reach an engagement rate of {r}% or higher.",
    "Reasons for refusal:\n- Video has less than {r}% engagement",
    "Engagement rate above {r}% of views",
    "engagement must be at least {r}% of viewers",
])

_ENG_MIN_WITH_RATE = st.builds(
    lambda tpl, r, case, bullet, wrap: (_apply_style(tpl.format(r=r), case, bullet, wrap), float(r)),
    _ENG_MIN_TPLS,
    _RATES,
    _CASE,
    _BULLET,
    _WRAP,
)

_ENG_MIN_LINE = _ENG_MIN_WITH_RATE.map(lambda item: item[0])

_LOW_ENG_LINE = st.builds(
    lambda tpl, case, bullet, wrap: _apply_style(tpl, case, bullet, wrap),
    st.sampled_from([
        "DO NOT post to accounts with low engagement",
        "It's unrelated to the game, or it has low engagement.",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)

_AUD_LINE = st.builds(
    lambda tpl, p, case, bullet, wrap: _apply_style(tpl.format(p=p), case, bullet, wrap),
    st.sampled_from([
        "T1 audience required",
        "Mandatory {p}% US Audience",
        "MUST get {p}% US audience or more",
        "{p}%+ audience from US, UK, Canada, Australia",
        "Your audience must be at least {p}% native to qualify for payout.",
        "Tier 1 majority, Tier 2 accepted",
        "engagement ... MUST get {p}% US audience or more",
        "Keep engagement natural; MUST get {p}% US audience or more",
    ]),
    _AUD_PCTS,
    _CASE,
    _BULLET,
    _WRAP,
)

_BENIGN_LINES = [
    "Authentic engagement only: no bots, purchased views",
    "Fake views or engagement, or paid boosting",
    "Hook viewers within the first 1-3 seconds to maximize watch time and engagement",
    "Target audience: casual squad gamers",
    "Prioritize audiences in the USA, Canada, and UK",
    "No minimum engagement rate",
    "Purpose: mass distribution and audience growth",
    "Keep likes and engagement visible",
]

_BENIGN_LINE = st.builds(
    lambda tpl, case, bullet, wrap: _apply_style(tpl, case, bullet, wrap),
    st.sampled_from(_BENIGN_LINES),
    _CASE,
    _BULLET,
    _WRAP,
)

_CODE_CANONICAL_TEXT = {
    "engagement_minimum": "Keep at least a 1% engagement rate.",
    "low_engagement_ban": "DO NOT post to accounts with low engagement.",
    "audience_demand": "Mandatory 50% US Audience.",
}


def _tmp_cfg_conn(td: str) -> tuple[Config, Any]:
    root = Path(td)
    home = root / "home"
    data = root / "data"
    home.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    accts_yaml = ["accounts:"]
    for a in loop_accounts():
        accts_yaml.append(
            f"  - id: {a['id']}\n    platform: {a['platform']}\n    niche: {a['niche']}\n"
            f"    active: true\n    posting: true\n    created_at: '{a['created_at']}'"
        )
    (home / "accounts.yaml").write_text("\n".join(accts_yaml) + "\n", encoding="utf-8")
    cfg = Config(home=home, data_dir=data)
    from autoclip import config as cfg_mod
    cfg = cfg_mod.load(home)
    conn = db.connect(cfg)
    return cfg, conn


# ---------------------------------------------------------------------------
# FR1 properties
# ---------------------------------------------------------------------------

@PROP
@given(
    want_eng=st.booleans(),
    want_low=st.booleans(),
    want_aud=st.booleans(),
    eng_item=_ENG_MIN_WITH_RATE,
    low_line=_LOW_ENG_LINE,
    aud_line=_AUD_LINE,
    benign=st.lists(_BENIGN_LINE, min_size=0, max_size=3),
    sep=_SEP,
    place_in_extra=st.booleans(),
    field_pct=st.one_of(st.none(), st.just(0.0), st.floats(min_value=0.1, max_value=10.0, allow_nan=False, allow_infinity=False)),
)
def test_fr1_realistic_rule_texts_match_expected_trap_subset_and_order(
    want_eng: bool,
    want_low: bool,
    want_aud: bool,
    eng_item: tuple[str, float],
    low_line: str,
    aud_line: str,
    benign: list[str],
    sep: str,
    place_in_extra: bool,
    field_pct: float | None,
):
    eng_line, eng_rate = eng_item
    parts = [CLEAN_BASE, *benign]
    expected_default: list[str] = []
    expected_zero: list[str] = []
    if (want_eng and eng_rate > 0.2) or (field_pct is not None and field_pct > 0.2):
        expected_default.append("engagement_minimum")
    if want_eng or (field_pct is not None and field_pct > 0):
        expected_zero.append("engagement_minimum")
    if want_eng:
        parts.append(eng_line)
    if want_low:
        expected_default.append("low_engagement_ban")
        expected_zero.append("low_engagement_ban")
        parts.append(low_line)
    if want_aud:
        expected_default.append("audience_demand")
        expected_zero.append("audience_demand")
        parts.append(aud_line)

    body = sep.join(parts)
    if place_in_extra:
        c = make_campaign(brief_text=CLEAN_BASE, min_engagement_pct=field_pct)
        got_default = fairrules.traps(c, extra_text=body)
        got_zero = fairrules.traps(c, extra_text=body, limit=0.0)
    else:
        c = make_campaign(brief_text=body, min_engagement_pct=field_pct)
        got_default = fairrules.traps(c)
        got_zero = fairrules.traps(c, limit=0.0)

    assert got_default == expected_default, (body, field_pct, got_default, expected_default)
    assert got_zero == expected_zero, (body, field_pct, got_zero, expected_zero)


@PROP
@given(
    benign=st.lists(_BENIGN_LINE, min_size=1, max_size=6),
    sep=_SEP,
)
def test_fr1_benign_texts_alone_always_produce_empty_traps(benign: list[str], sep: str):
    text = sep.join([CLEAN_BASE, *benign])
    c = make_campaign(brief_text=text, min_engagement_pct=None)
    assert fairrules.traps(c) == [], text

@PROP
@given(item=_ENG_MIN_WITH_RATE, benign=st.lists(_BENIGN_LINE, min_size=0, max_size=2), sep=_SEP)
def test_fr1_engagement_minimum_variants(item: tuple[str, float], benign: list[str], sep: str):
    line, rate = item
    text = sep.join([CLEAN_BASE, *benign, line])
    expected = ["engagement_minimum"] if rate > 0.2 else []
    assert fairrules.traps(make_campaign(brief_text=text)) == expected, (rate, text)
    assert fairrules.traps(make_campaign(brief_text=text), limit=0.0) == ["engagement_minimum"], text


@PROP
@given(line=_LOW_ENG_LINE, benign=st.lists(_BENIGN_LINE, min_size=0, max_size=2), sep=_SEP)
def test_fr1_low_engagement_ban_variants(line: str, benign: list[str], sep: str):
    text = sep.join([CLEAN_BASE, *benign, line])
    assert fairrules.traps(make_campaign(brief_text=text)) == ["low_engagement_ban"], text


@PROP
@given(line=_AUD_LINE, benign=st.lists(_BENIGN_LINE, min_size=0, max_size=2), sep=_SEP)
def test_fr1_audience_demand_variants(line: str, benign: list[str], sep: str):
    text = sep.join([CLEAN_BASE, *benign, line])
    assert fairrules.traps(make_campaign(brief_text=text)) == ["audience_demand"], text


@PROP
@given(
    filler=st.sampled_from(["...", "and watch time matter.", "is key for reach,", "helps clips grow;"]),
    pct=_AUD_PCTS,
    rate=_RATES,
    eng_tpl=st.sampled_from([
        "Engagement rate above {r}% of views",
        "engagement must be at least {r}% of viewers",
    ]),
    case=_CASE,
    bullet=_BULLET,
    wrap=_WRAP,
)
def test_fr1_engagement_near_audience_pct_vs_views_viewers_minimum(
    filler: str, pct: str, rate: str, eng_tpl: str, case: str, bullet: str, wrap: str
):
    aud_line = _apply_style(f"engagement {filler} MUST get {pct}% US audience or more", case, bullet, wrap)
    got_aud = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{aud_line}"))
    assert got_aud == ["audience_demand"], (aud_line, got_aud)

    eng_line = _apply_style(eng_tpl.format(r=rate), case, bullet, wrap)
    got_eng = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{eng_line}"))
    expected_eng = ["engagement_minimum"] if float(rate) > 0.2 else []
    assert got_eng == expected_eng, (rate, eng_line, got_eng)
    got_eng_zero = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{eng_line}"), limit=0.0)
    assert got_eng_zero == ["engagement_minimum"], (eng_line, got_eng_zero)



# ---------------------------------------------------------------------------
# FR2 property
# ---------------------------------------------------------------------------

@PROP
@given(
    codes=st.lists(st.sampled_from(fairrules.CODES), min_size=1, max_size=3, unique=True),
    status=st.sampled_from(["open", "picked", "joined"]),
)
def test_fr2_any_unfair_campaign_is_blocked_excluded_from_work_order_joins_and_buffer(codes: list[str], status: str):
    ordered = [c for c in fairrules.CODES if c in codes]
    brief = CLEAN_BASE + " " + " ".join(_CODE_CANONICAL_TEXT[c] for c in codes)
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            camp = make_campaign(
                id="cr-prop-fr2",
                source="contentrewards",
                status=status,
                score=9.0,
                ends_at=FAR,
                brief_text=brief,
                platforms=["instagram", "youtube"],
            )
            db.save_campaign(conn, camp, status=status)
            if status == "joined":
                memberrules.store(conn, "cr-prop-fr2", MEMBER_CLEAN, NOW)
            # Also seed a ready clip on the blocked campaign
            clip_file = cfg.home / "c.mp4"
            clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
            conn.execute(
                "INSERT INTO clips(campaign_id, path, json, score, status, created_at) "
                "VALUES ('cr-prop-fr2', ?, ?, 80.0, 'ready', ?)",
                (
                    str(clip_file),
                    json.dumps({
                        "campaign_id": "cr-prop-fr2",
                        "path": str(clip_file),
                        "duration_s": 30.0,
                        "score": 80.0,
                        "best_platform": "instagram",
                        "originality": ["context_card"],
                        "caption_text": "Hook line 1",
                        "phash": "ph1",
                    }),
                    NOW_ISO,
                ),
            )
            conn.commit()

            stored = db.get_campaign(conn, "cr-prop-fr2")
            blk = loop.campaign_block(conn, stored, NOW)
            assert blk == f"unfair rules: {', '.join(ordered)}"
            assert loop._permanently_refused(blk) is True
            assert "cr-prop-fr2" not in [x.id for _, _, x in loop.work_order(conn, cfg, now=NOW)]
            assert "cr-prop-fr2" not in loop.pending_joined(conn, NOW)
            assert loop._ready_clip_count(conn, NOW) == 0
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# FR3 property
# ---------------------------------------------------------------------------

@PROP
@given(
    codes=st.lists(st.sampled_from(fairrules.CODES), min_size=1, max_size=3, unique=True),
    mkt_off=st.booleans(),
    views=st.integers(min_value=100, max_value=500000),
)
def test_fr3_live_post_tracking_and_retention_unaffected_by_fr2_or_fr5(codes: list[str], mkt_off: bool, views: int):
    brief = CLEAN_BASE + " " + " ".join(_CODE_CANONICAL_TEXT[c] for c in codes)
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            camp = make_campaign(
                id="cr-prop-fr3",
                source="contentrewards",
                status="joined",
                ends_at=FAR,
                brief_text=brief,
            )
            db.save_campaign(conn, camp, status="joined")
            memberrules.store(conn, "cr-prop-fr3", MEMBER_CLEAN, NOW)
            if mkt_off:
                fairrules.set_marketplace(conn, "contentrewards", False)
            clip_file = cfg.home / "live.mp4"
            clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
            cur = conn.execute(
                "INSERT INTO clips(campaign_id, path, json, score, status, created_at) "
                "VALUES ('cr-prop-fr3', ?, '{}', 80.0, 'posted', ?)",
                (str(clip_file), NOW_ISO),
            )
            clip_id = int(cur.lastrowid)
            pcur = conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, post_url, status, posted_at, verified_public) "
                "VALUES (?, 'ig1', 'instagram', 'https://www.instagram.com/reel/PROPFR3/', 'published', ?, 1)",
                (clip_id, NOW_ISO),
            )
            post_id = int(pcur.lastrowid)
            conn.commit()

            assert loop.campaign_block(conn, db.get_campaign(conn, "cr-prop-fr3"), NOW) is not None
            track.run(conn, cfg, fetcher=lambda p, u: {"views": views, "likes": 10, "comments": 1}, sleep=False)
            assert track.latest_views(conn)[post_id][0] == views
            row = conn.execute("SELECT status, post_url FROM posts WHERE id=?", (post_id,)).fetchone()
            assert row["status"] == "published" and row["post_url"] == "https://www.instagram.com/reel/PROPFR3/"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# FR4 property
# ---------------------------------------------------------------------------

@PROP
@given(
    codes=st.lists(st.sampled_from(fairrules.CODES), min_size=1, max_size=3, unique=True),
    extra_block=st.sampled_from(["none", "sound_brief", "topic", "legal", "sound_flag"]),
)
def test_fr4_work_lifts_only_fr2_and_skip_removes_rules_ok(codes: list[str], extra_block: str):
    brief = CLEAN_BASE + " " + " ".join(_CODE_CANONICAL_TEXT[c] for c in codes)
    title = "Daily Podcast"
    if extra_block == "sound_brief":
        brief += " Official sound at 100% volume."
    elif extra_block == "topic":
        title = "Election Politics Highlights"
    elif extra_block == "legal":
        brief += " Clippers will be held liable and agree to indemnify the brand."

    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            db.save_campaign(
                conn,
                make_campaign(id="cr-p4", source="contentrewards", status="open", title=title, brief_text=brief, ends_at=FAR),
                status="open",
            )
            db.save_campaign(
                conn,
                make_campaign(
                    id="cr-other", source="contentrewards", status="open",
                    brief_text=CLEAN_BASE + " T1 audience required.", ends_at=FAR,
                ),
                status="open",
            )
            if extra_block == "sound_flag":
                db.kv_set(conn, "requires_sound:cr-p4", iso(NOW - timedelta(hours=1)))
            conn.commit()

            r = appbridge.dispatch(cfg, ["campaign-set", "--id", "cr-p4", "--action", "work"])
            if extra_block == "none":
                assert r["ok"] is True
                assert db.kv_get(conn, "rules_ok:cr-p4") is not None
                assert loop.campaign_block(conn, db.get_campaign(conn, "cr-p4"), NOW) is None
            else:
                assert loop.campaign_block(conn, db.get_campaign(conn, "cr-p4"), NOW) is not None

            # Other unfair campaign stays blocked regardless
            assert loop.campaign_block(conn, db.get_campaign(conn, "cr-other"), NOW) == "unfair rules: audience_demand"

            # Skip always removes rules_ok
            appbridge.dispatch(cfg, ["campaign-set", "--id", "cr-p4", "--action", "skip"])
            assert db.kv_get(conn, "rules_ok:cr-p4") is None
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# FR5 property
# ---------------------------------------------------------------------------

@PROP
@given(
    off_markets=st.sets(st.sampled_from(["clipster", "vyro", "contentrewards"])),
    with_rules_ok=st.booleans(),
)
def test_fr5_marketplace_off_blocks_exact_subset_and_ignores_rules_ok(off_markets: set[str], with_rules_ok: bool):
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            from autoclip.submit import vyro as submit_vyro

            submit_vyro.note_linked(
                conn,
                {"data": [{"platform": "instagram", "username": "ig1_handle", "status": {"id": "active"}}]},
                now_iso=NOW_ISO,
            )
            for m in ("clipster", "vyro", "contentrewards"):
                fairrules.set_marketplace(conn, m, m not in off_markets)
                cid = f"{m}-p5"
                db.save_campaign(
                    conn,
                    make_campaign(
                        id=cid, source=m, status="open", brief_text=CLEAN_BASE, ends_at=FAR,
                        score_factors={"clipster_brief": __import__("autoclip.clipsterbrief", fromlist=["snapshot"]).snapshot([], complete=True)} if m == "clipster" else {},
                    ),
                    status="open",
                )
                if with_rules_ok:
                    db.kv_set(conn, f"rules_ok:{cid}", "1")
            conn.commit()

            for m in ("clipster", "vyro", "contentrewards"):
                blk = loop.campaign_block(conn, db.get_campaign(conn, f"{m}-p5"), NOW)
                if m in off_markets:
                    assert blk == f"marketplace off: {m}"
                    assert loop._permanently_refused(blk) is True
                else:
                    assert blk is None
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# FR6 property
# ---------------------------------------------------------------------------

@PROP
@given(
    ops=st.lists(
        st.tuples(st.sampled_from(["clipster", "vyro", "clipping", "tryshoot", "contentrewards"]), st.booleans()),
        min_size=0,
        max_size=10,
    ),
    bad_name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=16).filter(
        lambda x: "".join(ch for ch in x if ch.isalnum()) not in {
            "clipster", "vyro", "clipping", "clippingnet", "tryshoot", "shoot", "contentrewards", "cr"
        }
    ),
)
def test_fr6_marketplaces_verbs_order_idempotence_and_unknown_name(ops: list[tuple[str, bool]], bad_name: str):
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            # Start from fresh install (no posts)
            expected = {"clipster": True, "vyro": True, "clipping": True, "tryshoot": True, "contentrewards": False}
            for name, val in ops:
                flag = "true" if val else "false"
                r1 = appbridge.dispatch(cfg, ["marketplaces-set", "--name", name, "--new-clips", flag])
                r2 = appbridge.dispatch(cfg, ["marketplaces-set", "--name", name, "--new-clips", flag])
                assert r1["ok"] is True and r2["ok"] is True
                expected[name] = val

            kv_before = conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()
            got = appbridge.dispatch(cfg, ["marketplaces-get"])
            kv_after = conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()
            assert got["ok"] is True
            assert [(r["key"], r["value"]) for r in kv_before] == [(r["key"], r["value"]) for r in kv_after]
            assert [row["name"] for row in got["marketplaces"]] == [
                "clipster", "vyro", "clipping", "tryshoot", "contentrewards"
            ]
            assert {row["name"]: row["new_clips"] for row in got["marketplaces"]} == expected

            err = appbridge.dispatch(cfg, ["marketplaces-set", "--name", bad_name, "--new-clips", "false"])
            assert err["ok"] is False and err["code"] == "no_such_marketplace"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# FR7 property
# ---------------------------------------------------------------------------

_HANDLES = st.sampled_from(["alpha_clips", "beta_studio", "gamma_tv", "delta_cuts"])


@PROP
@given(
    poster=_HANDLES,
    accounts=st.lists(
        st.fixed_dictionaries({
            "_id": st.from_regex(r"sa-[a-z0-9]{4}", fullmatch=True),
            "platform": st.sampled_from(["instagram", "youtube", "tiktok"]),
            "username": _HANDLES,
            "connectionType": st.sampled_from(["oauth", "oauth", "manual"]),
            "status": st.sampled_from([{"id": "active"}, {"id": "unlinked"}, "active"]),
        }),
        min_size=0,
        max_size=6,
    ),
)
def test_fr7_vyro_oauth_selection_matches_poster_handle_and_never_wrong_account(
    poster: str,
    accounts: list[dict[str, Any]],
):
    # Ensure distinct ids so we can verify exact selection
    dedup: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for a in accounts:
        if a["_id"] not in seen_ids:
            seen_ids.add(a["_id"])
            dedup.append(a)

    valid_ids = {
        a["_id"]
        for a in dedup
        if a["platform"] == "instagram"
        and a["connectionType"] == "oauth"
        and (a["status"] == "active" or (isinstance(a["status"], dict) and a["status"].get("id") == "active"))
        and a["username"].lower() == poster.lower()
    }
    picked = submit_vyro_mod._find_oauth_account({"socialAccounts": dedup}, "instagram", handle=f"@{poster}")
    if valid_ids:
        assert picked in valid_ids, (poster, dedup, picked)
    else:
        assert picked is None, (poster, dedup, picked)


# ---------------------------------------------------------------------------
# FR8 property
# ---------------------------------------------------------------------------

@PROP
@given(
    deadline=st.one_of(
        st.none(),
        st.dates(min_value=date(2026, 12, 20), max_value=date(2027, 2, 15)),
    ),
    now_day=st.dates(min_value=date(2026, 12, 20), max_value=date(2027, 1, 20)),
    now_hour=st.integers(min_value=0, max_value=23),
    delay_days=st.integers(min_value=1, max_value=30),
)
def test_fr8_deadline_gate_and_factors_follow_spec(
    deadline: date | None,
    now_day: date,
    now_hour: int,
    delay_days: int,
):
    now_dt = datetime(now_day.year, now_day.month, now_day.day, now_hour, 30, tzinfo=timezone.utc)
    camp = make_campaign(
        id="cr-p8",
        source="contentrewards",
        ends_at=FAR,
        payout_delay_days=delay_days,
        cpm_by_platform={"instagram": 2.0},
    )
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(home=Path(td) / "h", data_dir=Path(td) / "d", deadline=deadline)
        scored = scoring.score(camp, cfg, now=now_dt)
        sf = scored.score_factors
        has_deadline_gate = any(g.startswith("cannot_cash_out_by_deadline:slack_") for g in sf["gate_reasons"])
        if deadline is None or now_dt > datetime(deadline.year, deadline.month, deadline.day, 23, 59, 59, tzinfo=timezone.utc):
            assert not has_deadline_gate
            assert sf["days_to_deadline"] is None
            assert sf["cash_out_slack_days"] is None
            assert sf["Pc"] == 1.0
        else:
            assert sf["days_to_deadline"] is not None
            assert sf["cash_out_slack_days"] is not None


# ---------------------------------------------------------------------------
# Real-brief demands in requirements.unmet and edit-forbidding gate (98a56cd)
# ---------------------------------------------------------------------------

_LOGO_LINE = st.builds(
    _apply_style,
    st.sampled_from([
        "ADD PROVIDED LOGO FROM THE SAME FOLDER!",
        "ADD LOGO BELOW THE CLIP",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)

_OVERLAY_LINE = st.builds(
    _apply_style,
    st.sampled_from([
        "ADD TWITCH WATERMARK",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)

_DEDICATED_LINE = st.builds(
    _apply_style,
    st.sampled_from([
        "POST FROM A FULLY BRANDED PSP1G PAGE",
        "Post only from a NEW TikTok account made for this project",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)

_PINNED_LINE = st.builds(
    _apply_style,
    st.sampled_from([
        "COMMENT SONG NAME + LIKE OWN COMMENT",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)

_CLEAN_REQ_LINE = st.builds(
    _apply_style,
    st.sampled_from([
        "Logo is optional.",
        "No logo required.",
        "Watermark is optional.",
        "Do not add a watermark.",
        "Branded page is optional.",
        "No need for a dedicated account.",
        "Optional: comment song name + like own comment.",
    ]),
    _CASE,
    _BULLET,
    _WRAP,
)


@PROP
@given(
    want_logo=st.booleans(),
    want_overlay=st.booleans(),
    want_dedicated=st.booleans(),
    want_pinned=st.booleans(),
    logo_line=_LOGO_LINE,
    ov_line=_OVERLAY_LINE,
    ded_line=_DEDICATED_LINE,
    pin_line=_PINNED_LINE,
    clean=st.lists(_CLEAN_REQ_LINE, min_size=0, max_size=3),
    sep=_SEP,
)
def test_fr8_real_brief_requirements_demands_and_negations(
    want_logo: bool,
    want_overlay: bool,
    want_dedicated: bool,
    want_pinned: bool,
    logo_line: str,
    ov_line: str,
    ded_line: str,
    pin_line: str,
    clean: list[str],
    sep: str,
):
    from autoclip import requirements

    parts = [CLEAN_BASE, *clean]
    expected: set[str] = set()
    if want_logo:
        parts.append(logo_line)
        expected.add("required_logo")
    if want_overlay:
        parts.append(ov_line)
        expected.add("required_overlay")
    if want_dedicated:
        parts.append(ded_line)
        expected.add("dedicated_account")
    if want_pinned:
        parts.append(pin_line)
        expected.add("pinned_comment")

    body = sep.join(parts)
    got = set(requirements.unmet(make_campaign(brief_text=body)))
    assert got == expected, (body, got, expected)


@PROP
@given(
    case=_CASE,
    bullet=_BULLET,
    forbid_edits=st.booleans(),
)
def test_fr8_reuploads_without_edits_vs_post_without_edits(case: str, bullet: str, forbid_edits: bool):
    phrase = "post without edits" if forbid_edits else "REUPLOADS WITHOUT EDITS"
    line = _apply_style(phrase, case, bullet, "plain")
    camp = make_campaign(
        id="cr-p8-edit",
        source="contentrewards",
        ends_at=FAR,
        brief_text=f"{CLEAN_BASE}\n{line}",
        cpm_by_platform={"instagram": 2.0},
    )
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(home=Path(td) / "h", data_dir=Path(td) / "d")
        scored = scoring.score(camp, cfg, now=NOW)
        has_gate = any(g.startswith("brief_forbids_required_edits") for g in scored.score_factors["gate_reasons"])
        assert has_gate is forbid_edits, (line, scored.score_factors["gate_reasons"])


# ---------------------------------------------------------------------------
# FR1 property: absent or zero mention + real mention of same rule, any order
# ---------------------------------------------------------------------------

_ABSENT_MENTION = {
    "engagement_minimum": st.sampled_from([
        "No minimum engagement on YouTube.",
        "YouTube has 0% minimum engagement rate.",
        "No engagement requirement on Shorts.",
    ]),
    "low_engagement_ban": st.sampled_from([
        "We do not penalise low engagement on Shorts.",
        "Shorts: low engagement is fine.",
        "No rejection for low engagement on YouTube.",
    ]),
    "audience_demand": st.sampled_from([
        "No US audience requirement on YouTube.",
        "No Tier 1 requirement.",
        "Any country audience is welcome on Shorts.",
    ]),
}

_REAL_MENTION = {
    "engagement_minimum": st.builds(
        lambda tpl, r: (tpl.format(r=r), float(r)),
        st.sampled_from([
            "On Instagram the minimum engagement rate is {r}%.",
            "Instagram: {r}% minimum engagement rate required.",
            "Reels engagement must be at least {r}% of viewers.",
        ]),
        _RATES,
    ),
    "low_engagement_ban": st.sampled_from([
        "On Reels, low engagement clips are not eligible for payout.",
        "Reels: low engagement clips will be rejected.",
        "Low engagement posts do not qualify for payout.",
    ]),
    "audience_demand": st.builds(
        lambda tpl, p: tpl.format(p=p),
        st.sampled_from([
            "On Instagram, {p}% US audience required.",
            "Instagram: MUST get {p}% US audience or more.",
            "Instagram: Tier 1 majority, Tier 2 accepted.",
        ]),
        _AUD_PCTS,
    ),
}


@PROP
@given(
    code=st.sampled_from(fairrules.CODES),
    absent_first=st.booleans(),
    layout=st.sampled_from(["sentences", "dash_bullets", "star_bullets", "dot_bullets", "html_li"]),
    case=_CASE,
    data=st.data(),
)
def test_fr1_absent_or_zero_mention_never_hides_real_mention_in_either_order(
    code: str,
    absent_first: bool,
    layout: str,
    case: str,
    data: st.DataObject,
):
    absent = data.draw(_ABSENT_MENTION[code])
    drawn_real = data.draw(_REAL_MENTION[code])
    if code == "engagement_minimum":
        real, real_rate = drawn_real
    else:
        real, real_rate = drawn_real, None

    def _case(t: str) -> str:
        if case == "upper":
            return t.upper()
        if case == "lower":
            return t.lower()
        if case == "title":
            return t.title()
        return t

    a, r = _case(absent), _case(real)
    pair = (a, r) if absent_first else (r, a)

    if layout == "sentences":
        combined = f"{pair[0]} {pair[1]}"
        only_absent = a
    elif layout == "dash_bullets":
        combined = f"- {pair[0]}\n- {pair[1]}"
        only_absent = f"- {a}"
    elif layout == "star_bullets":
        combined = f"* {pair[0]}\n* {pair[1]}"
        only_absent = f"* {a}"
    elif layout == "dot_bullets":
        combined = f"• {pair[0]}\n• {pair[1]}"
        only_absent = f"• {a}"
    else:
        combined = f"<ul><li>{pair[0]}</li><li>{pair[1]}</li></ul>"
        only_absent = f"<ul><li>{a}</li></ul>"

    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{only_absent}")) == [], (code, only_absent)
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{only_absent}"), limit=0.0) == [], (code, only_absent)
    got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{combined}"))
    expected_default = [code] if (code != "engagement_minimum" or (real_rate is not None and real_rate > 0.2)) else []
    assert got == expected_default, (code, real_rate, absent_first, layout, combined, got)
    got_zero = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{combined}"), limit=0.0)
    assert got_zero == [code], (code, absent_first, layout, combined, got_zero)


# ---------------------------------------------------------------------------
# Gap 1 property: 2 or 3 mentions in the SAME wording family, real at any index
# ---------------------------------------------------------------------------

_SAME_WORDING_FAMILIES = {
    "engagement_minimum": [
        (
            "No minimum engagement on {p}.",
            "Minimum engagement applies on {p}.",
        ),
        (
            "0% minimum engagement rate on {p}.",
            "{r}% minimum engagement rate on {p}.",
        ),
        (
            "No engagement rate above {r}% of views on {p}.",
            "Engagement rate above {r}% of views on {p}.",
        ),
        (
            "Not rejected for less than 0% engagement on {p}.",
            "Rejected for less than {r}% engagement on {p}.",
        ),
    ],
    "low_engagement_ban": [
        (
            "Low engagement clips are not rejected on {p}.",
            "Low engagement clips are rejected on {p}.",
        ),
        (
            "Low engagement clips are eligible for payout on {p}.",
            "Low engagement clips are not eligible for payout on {p}.",
        ),
    ],
    "audience_demand": [
        (
            "No {pct}% US audience required on {p}.",
            "{pct}% US audience required on {p}.",
        ),
        (
            "No Tier 1 audience required on {p}.",
            "Tier 1 audience required on {p}.",
        ),
        (
            "No Tier 1 majority on {p}.",
            "Tier 1 majority, Tier 2 accepted on {p}.",
        ),
    ],
}


@PROP
@given(
    code=st.sampled_from(fairrules.CODES),
    total_mentions=st.sampled_from([2, 3]),
    layout=st.sampled_from(["sentences", "dash_bullets", "html_li"]),
    case=_CASE,
    rate=_RATES,
    pct=_AUD_PCTS,
    data=st.data(),
)
def test_fr1_same_wording_two_or_three_mentions_find_real_at_any_position(
    code: str,
    total_mentions: int,
    layout: str,
    case: str,
    rate: str,
    pct: str,
    data: st.DataObject,
):
    absent_tpl, real_tpl = data.draw(st.sampled_from(_SAME_WORDING_FAMILIES[code]))
    real_pos = data.draw(st.integers(min_value=0, max_value=total_mentions - 1))
    platforms = ["YouTube", "TikTok", "Instagram"]

    def _c(txt: str) -> str:
        if case == "upper":
            return txt.upper()
        if case == "lower":
            return txt.lower()
        if case == "title":
            return txt.title()
        return txt

    absent_items = [
        _c(absent_tpl.format(p=platforms[i], r=rate, pct=pct))
        for i in range(total_mentions - 1)
    ]
    real_item = _c(real_tpl.format(p=platforms[total_mentions - 1], r=rate, pct=pct))
    items = list(absent_items)
    items.insert(real_pos, real_item)

    if layout == "sentences":
        combined = " ".join(items)
        absent_only = " ".join(absent_items)
    elif layout == "dash_bullets":
        combined = "\n".join(f"- {x}" for x in items)
        absent_only = "\n".join(f"- {x}" for x in absent_items)
    else:
        combined = "<ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>"
        absent_only = "<ul>" + "".join(f"<li>{x}</li>" for x in absent_items) + "</ul>"

    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{absent_only}")) == [], (
        code, absent_only
    )
    assert fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{absent_only}"), limit=0.0) == [], (
        code, absent_only
    )
    got = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{combined}"))
    expected_default = [code] if (code != "engagement_minimum" or "{r}" not in real_tpl or float(rate) > 0.2) else []
    assert got == expected_default, (code, rate, total_mentions, real_pos, layout, combined, got)
    got_zero = fairrules.traps(make_campaign(brief_text=f"{CLEAN_BASE}\n{combined}"), limit=0.0)
    assert got_zero == [code], (code, total_mentions, real_pos, layout, combined, got_zero)


# ---------------------------------------------------------------------------
# Gap 4 property: FR5 marketplace spelling normalization
# ---------------------------------------------------------------------------

_CR_SPELLINGS = st.sampled_from([
    "contentrewards",
    "ContentRewards",
    "CONTENTREWARDS",
    "Content Rewards",
    "content rewards",
    "CONTENT REWARDS",
    "content-rewards",
    "Content-Rewards",
    "CONTENT-REWARDS",
])


@PROP
@given(
    set_spelling=_CR_SPELLINGS,
    camp_spelling=_CR_SPELLINGS,
    on=st.booleans(),
)
def test_fr5_marketplace_spellings_in_app_command_and_campaign_agree(
    set_spelling: str, camp_spelling: str, on: bool
):
    with tempfile.TemporaryDirectory() as td:
        cfg, conn = _tmp_cfg_conn(td)
        try:
            flag = "true" if on else "false"
            r = appbridge.dispatch(cfg, ["marketplaces-set", "--name", set_spelling, "--new-clips", flag])
            assert r["ok"] is True, (set_spelling, r)
            c = make_campaign(
                id="cr-spell-prop",
                source=camp_spelling,
                status="open",
                brief_text=CLEAN_BASE,
                ends_at=FAR,
            )
            db.save_campaign(conn, c, status="open")
            blk = loop.campaign_block(conn, db.get_campaign(conn, "cr-spell-prop"), NOW)
            if on:
                assert blk is None, (set_spelling, camp_spelling, blk)
            else:
                assert blk == "marketplace off: contentrewards", (set_spelling, camp_spelling, blk)
        finally:
            conn.close()
