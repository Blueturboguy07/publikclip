"""VY12: closed-list required on-screen hooks, required phrase, old-engine guard, and pre-post hold.

Written strictly from docs/INVARIANTS.md (VY12) and public interfaces without inspecting
production implementation internals.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip, db, loop, requirements
from autoclip import post as postmod
from autoclip.types import ClipRecord, Source
from conftest import DEFAULT_ACCOUNTS, MIDDAY, make_campaign
from loopkit import install_post_spy, loop_accounts, neutralize_stages, pick_campaign, seed_ready_clip, utcnow

SEED = 20261228
YT_CHANNEL = "UCvy12HookTestChan001"


def _prop(n: int = 50):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _camp_with_on_screen(
    on_screen: str = "",
    *,
    brief: str = "",
    title: str = "Generic Creator Campaign",
    in_inputs: bool = False,
    required_tags: list[str] | None = None,
    required_mentions: list[str] | None = None,
    cid: str = "vy12-camp",
):
    sf: dict = {}
    if on_screen:
        if in_inputs:
            sf = {"inputs": {"on_screen_text": on_screen}}
        else:
            sf = {"on_screen_text": on_screen}
    return make_campaign(
        id=cid,
        title=title,
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0},
        brief_text=brief,
        score_factors=sf,
        required_tags=required_tags or ["#promo"],
        required_mentions=required_mentions or ["@brand"],
    )


def _make_fake_engine_repo(base: Path, *, fields: list[str]) -> Path:
    repo = base / "fake-engine"
    opt_dir = repo / "pipeline" / "publikclip_pipeline" / "autoclip_profile"
    opt_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "from dataclasses import dataclass, field",
        "",
        "@dataclass",
        "class AutoclipOptions:",
    ]
    for name in fields:
        if name == "required_hooks":
            lines.append("    required_hooks: list[str] = field(default_factory=list)")
        elif name == "hook_must_contain":
            lines.append('    hook_must_contain: str = ""')
        else:
            lines.append(f'    {name}: str = ""')
    (opt_dir / "options.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return repo


def _install_fake_pipeline_with_hooks(
    monkeypatch,
    env,
    clips_dir: Path,
    hook_texts: list[str],
    *,
    job_id: str = "vy12-job-1",
) -> Path:
    job_dir = env.cfg.clip_jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    score_clips = []
    for i, text in enumerate(hook_texts):
        mp4 = clips_dir / f"raw_{i}.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
        outputs.append({
            "clip": i,
            "clip_index": i,
            "job_id": job_id,
            "path": str(mp4),
            "segments": [{"start": 30.0 * i, "end": 30.0 * i + 24.0}],
            "duration": 24.0,
            "score": 8.5 - 0.1 * i,
            "best_platform": "instagram",
            "caption_preset": "classic",
            "card_style": "headline",
            "hook_archetype": "curiosity_gap",
            "hook_overlay": {"text": text, "archetype": "curiosity_gap", "start": 0.0, "end": 3.0, "exact": True},
            "originality": ["captions", "headline"],
            "cap_dialogue_count": 6,
            "qc": {"ok": True},
        })
        score_clips.append({
            "clip": i,
            "score": 8.5 - 0.1 * i,
            "best_platform": "instagram",
            "summary": "Speaker shares an unexpected tactic.",
            "quote": "Speaker shares an unexpected tactic.",
            "mode": "spoken",
            "hashtags": ["#podcast", "#clips", "#creator"],
        })
    (job_dir / "render.json").write_text(
        json.dumps({"job_id": job_id, "captions_burned": True, "outputs": outputs}),
        encoding="utf-8",
    )
    (job_dir / "score.json").write_text(
        json.dumps({"job_id": job_id, "clips": score_clips}),
        encoding="utf-8",
    )
    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": job_id}))
    monkeypatch.setattr(clip, "_compute_clip_phash", lambda p: f"{abs(hash(Path(p).name)):016x}"[:16])
    return job_dir


# ---------------------------------------------------------------------------
# 1. VY12(a): Realistic campaign text parsing (examples & false positives)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "label, on_screen, brief, rules_text, expected_r, expected_p",
    [
        (
            "straight_quotes_slash",
            'Opening text must be one of "Wait until the end" / "Nobody talks about this" / "I tried this for 30 days"',
            "",
            "",
            ["Wait until the end", "Nobody talks about this", "I tried this for 30 days"],
            "",
        ),
        (
            "curly_quotes_commas_and_or",
            'Choose one from \u201cWhy top founders skip meetings\u201d, \u201cThis habit saved 10 hours\u201d, or \u201cStop doing this at work\u201d',
            "",
            "",
            [
                "Why top founders skip meetings",
                "This habit saved 10 hours",
                "Stop doing this at work",
            ],
            "",
        ),
        (
            "mixed_straight_and_curly_semicolon",
            'Pick from "First line here"; \u201cSecond line here.\u201d; "Third line!"',
            "",
            "",
            ["First line here", "Second line here.", "Third line!"],
            "",
        ),
        (
            "bullet_list_direct",
            (
                "Use one of these:\n"
                "- \"This changed my mornings\"\n"
                "- \"Why I stopped drinking coffee\"\n"
                "- \"The 5am mistake everyone makes\""
            ),
            "",
            "",
            [
                "This changed my mornings",
                "Why I stopped drinking coffee",
                "The 5am mistake everyone makes",
            ],
            "",
        ),
        (
            "bullet_list_newlines",
            (
                "Use one of these hooks in the first 3 seconds:\n"
                "- \"This changed my mornings\"\n"
                "- \"Why I stopped drinking coffee\"\n"
                "- \"The 5am mistake everyone makes\""
            ),
            "",
            "",
            [
                "This changed my mornings",
                "Why I stopped drinking coffee",
                "The 5am mistake everyone makes",
            ],
            "",
        ),
        (
            "numbered_and_unicode_bullets_curly",
            (
                "Select one of the following:\n"
                "\u2022 \u201cHe broke the record twice\u201d\n"
                "\u2022 \u201cWatch his reaction at 0:04\u201d"
            ),
            "",
            "",
            ["He broke the record twice", "Watch his reaction at 0:04"],
            "",
        ),
        (
            "mixed_languages_spanish_french_english",
            (
                'Pick one from "Nadie habla de esto" / '
                '\u201cPersonne ne t\'a dit \u00e7a\u201d or '
                '"Wait until you see the ending"'
            ),
            "",
            "",
            [
                "Nadie habla de esto",
                "Personne ne t'a dit \u00e7a",
                "Wait until you see the ending",
            ],
            "",
        ),
        (
            "on_screen_line_inside_brief_text",
            "",
            (
                "Clip vertical 9:16 highlights.\n"
                'On-screen text: Choose from "How to save $500 a month" or "The budget trick banks hate"\n'
                "Keep audio loud and clear."
            ),
            "",
            ["How to save $500 a month", "The budget trick banks hate"],
            "",
        ),
        (
            "rules_text_argument_closed_list",
            "",
            "General podcast brief.",
            'On-screen text: Use one of "She built this in a weekend" / "Zero funding, $10k MRR"',
            ["She built this in a weekend", "Zero funding, $10k MRR"],
            "",
        ),
        (
            "closed_list_takes_precedence_over_phrase",
            (
                'Show "Acme" in the first 3 seconds. '
                'Use one of "Acme broke the market" or "Why Acme won"'
            ),
            "",
            "",
            ["Acme broke the market", "Why Acme won"],
            "",
        ),
        (
            "phrase_show_first_3_seconds",
            'Show "Acme AI" in the first 3 seconds',
            "",
            "",
            [],
            "Acme AI",
        ),
        (
            "phrase_display_first_three_seconds_curly",
            'Display \u201cDr. Rivera\u201d in the first three seconds of the clip.',
            "",
            "",
            [],
            "Dr. Rivera",
        ),
        (
            "phrase_put_first_2_seconds",
            'Put "Kora Labs" in the first 2 seconds.',
            "",
            "",
            [],
            "Kora Labs",
        ),
        (
            "phrase_keep_first_five_seconds_accented",
            'Keep "Caf\u00e9 Sol" in the first five seconds.',
            "",
            "",
            [],
            "Caf\u00e9 Sol",
        ),
        (
            "phrase_hook_text_must_contain",
            "",
            'Hook text must contain "Apex Studio" on every clip.',
            "",
            [],
            "Apex Studio",
        ),
        (
            "phrase_headline_must_include",
            "",
            'The headline must include "Mira Chen".',
            "",
            [],
            "Mira Chen",
        ),
        (
            "phrase_headline_must_name",
            "",
            'Headline must name "Zara Vane" clearly.',
            "",
            [],
            "Zara Vane",
        ),
    ],
)
def test_vy12a_realistic_campaign_texts_parse_correctly(
    label, on_screen, brief, rules_text, expected_r, expected_p
):
    c = _camp_with_on_screen(on_screen, brief=brief, cid=f"vy12-{label}")
    got_r, got_p = requirements.on_screen_hook_rules(c, rules_text=rules_text)
    assert got_r == expected_r, f"{label}: got R={got_r!r}, expected {expected_r!r}"
    assert got_p == expected_p, f"{label}: got p={got_p!r}, expected {expected_p!r}"


def test_vy12a_reads_from_score_factors_inputs_and_ignores_campaign_name():
    c = _camp_with_on_screen(
        'Choose one from "Line Alpha" or "Line Beta"',
        title="Totally Unrelated Brand Name XYZ",
        in_inputs=True,
    )
    r1, p1 = requirements.on_screen_hook_rules(c)
    assert (r1, p1) == (["Line Alpha", "Line Beta"], "")

    c2 = _camp_with_on_screen(
        'Choose one from "Line Alpha" or "Line Beta"',
        title="Another Completely Different Show",
        in_inputs=True,
    )
    r2, p2 = requirements.on_screen_hook_rules(c2)
    assert (r2, p2) == (r1, p1)


@pytest.mark.parametrize(
    "label, on_screen, brief, rules_text",
    [
        (
            "hashtag_list_with_introducer",
            "",
            'Choose one of "#fyp", "#podcast", "#clips" for your post.',
            "",
        ),
        (
            "hashtag_list_slash_in_on_screen",
            'Use one of "#brand" / "#promo" / "#ad"',
            "",
            "",
        ),
        (
            "example_captions_not_hook_list",
            "",
            (
                'Example captions you can adapt:\n'
                '- "Best interview moment of the year"\n'
                '- "Wait until you hear his answer"\n'
                '- "This explains everything"'
            ),
            "",
        ),
        (
            "example_captions_with_introducer_not_hook_list",
            "",
            'Choose one of these example captions: "Best clip of the week" or "Watch till the end".',
            "",
        ),
        (
            "caption_choose_one_of_not_on_screen_hook",
            "",
            'Post caption: choose one of "Link in bio for full episode" or "New drop every Friday".',
            "",
        ),
        (
            "single_quoted_string_not_closed_list",
            'Use one of "Only one option listed"',
            "",
            "",
        ),
        (
            "plain_brief_without_hook_demand",
            "Keep on-screen text clean and readable in the first 3 seconds.",
            "Upload 9:16 clips with loud audio and accurate subtitles.",
            "No watermarks or unaffiliated hashtags.",
        ),
        (
            "unrelated_quotes_no_introducer",
            "",
            'The host often says "stay curious" and "build fast" during Q&A.',
            "",
        ),
    ],
)
def test_vy12a_non_hook_lists_and_plain_briefs_return_empty(label, on_screen, brief, rules_text):
    c = _camp_with_on_screen(on_screen, brief=brief, cid=f"vy12-neg-{label}")
    r, p = requirements.on_screen_hook_rules(c, rules_text=rules_text)
    assert (r, p) == ([], ""), f"{label}: false positive parsed ({r!r}, {p!r})"


# ---------------------------------------------------------------------------
# 2. VY12(b): clip.build_options and post title independence
# ---------------------------------------------------------------------------

def test_vy12b_build_options_passes_required_hooks_and_phrase(make_env):
    env = make_env(loop_accounts())
    c_list = _camp_with_on_screen('Use one of "Hook One" / "Hook Two"', cid="vy12-opt-list")
    opts_list = clip.build_options(env.conn, env.cfg, c_list)
    assert opts_list.get("required_hooks") == ["Hook One", "Hook Two"]
    assert opts_list.get("hook_overlay") is True
    assert not opts_list.get("hook_must_contain")

    c_phrase = _camp_with_on_screen('Show "Velo AI" in the first 3 seconds', cid="vy12-opt-phrase")
    opts_phrase = clip.build_options(env.conn, env.cfg, c_phrase)
    assert opts_phrase.get("hook_must_contain") == "Velo AI"
    assert opts_phrase.get("hook_overlay") is True
    assert not opts_phrase.get("required_hooks")

    c_plain = _camp_with_on_screen("", brief="Normal vertical clip campaign.", cid="vy12-opt-plain")
    opts_plain = clip.build_options(env.conn, env.cfg, c_plain)
    assert not opts_plain.get("required_hooks")
    assert not opts_plain.get("hook_must_contain")


def test_vy12b_post_title_stays_ours_when_required_hooks_set():
    c = _camp_with_on_screen(
        'Use one of "Required Screen Hook A" or "Required Screen Hook B"',
        required_tags=["#acme", "#ad"],
        required_mentions=["@acme"],
    )
    our_hook = "Founder breaks down the exact pricing mistake"
    built = clip.build_caption(
        c,
        our_hook,
        ["#startup", "#business", "#founders"],
        "youtube",
    )
    assert our_hook.lower() in built["title"].lower()
    assert "Required Screen Hook A" not in built["title"]
    assert "Required Screen Hook B" not in built["title"]

    full, yt_title = postmod.paid_text(
        "youtube",
        built["caption"],
        built["hashtags"],
        None,
        c,
    )
    assert our_hook.lower() in yt_title.lower()
    assert "Required Screen Hook A" not in yt_title


# ---------------------------------------------------------------------------
# 3. VY12(c): Old-engine compatibility guard
# ---------------------------------------------------------------------------

def test_vy12c_engine_option_names_and_missing_hook_options(make_env, tmp_path: Path):
    env = make_env(loop_accounts())
    c_list = _camp_with_on_screen('Use one of "Alpha line" or "Beta line"', cid="vy12-eng-list")
    c_phrase = _camp_with_on_screen('Show "Nova" in the first 3 seconds', cid="vy12-eng-phrase")
    c_plain = _camp_with_on_screen("", brief="Plain brief.", cid="vy12-eng-plain")

    # Old engine without either option
    old_repo = _make_fake_engine_repo(tmp_path / "old", fields=["title", "hook_overlay"])
    env.cfg.publikclip_repo = old_repo
    names_old = clip.engine_option_names(env.cfg)
    assert isinstance(names_old, set)
    assert "hook_overlay" in names_old
    assert "required_hooks" not in names_old
    assert "hook_must_contain" not in names_old
    assert clip.missing_hook_options(env.cfg, c_list) == ["required_hooks"]
    assert clip.missing_hook_options(env.cfg, c_phrase) == ["hook_must_contain"]
    assert clip.missing_hook_options(env.cfg, c_plain) == []

    # Partial engine with required_hooks only
    part_repo = _make_fake_engine_repo(tmp_path / "partial", fields=["title", "required_hooks"])
    env.cfg.publikclip_repo = part_repo
    assert clip.missing_hook_options(env.cfg, c_list) == []
    assert clip.missing_hook_options(env.cfg, c_phrase) == ["hook_must_contain"]

    # Current engine with both options
    new_repo = _make_fake_engine_repo(
        tmp_path / "new", fields=["title", "hook_overlay", "required_hooks", "hook_must_contain"]
    )
    env.cfg.publikclip_repo = new_repo
    assert clip.missing_hook_options(env.cfg, c_list) == []
    assert clip.missing_hook_options(env.cfg, c_phrase) == []

    # Unreadable / missing repo never raises, returns None, and fails closed on hook options
    env.cfg.publikclip_repo = tmp_path / "does-not-exist"
    assert clip.engine_option_names(env.cfg) is None
    assert clip.missing_hook_options(env.cfg, c_list) == ["required_hooks"]
    assert clip.missing_hook_options(env.cfg, c_phrase) == ["hook_must_contain"]
    assert clip.missing_hook_options(env.cfg, c_plain) == []


def test_vy12c_old_engine_blocks_campaign_and_clip_run_produces_no_clip_or_noclip(
    make_env, tmp_path: Path, monkeypatch
):
    env = make_env(loop_accounts())
    old_repo = _make_fake_engine_repo(tmp_path / "old_run", fields=["title", "hook_overlay"])
    env.cfg.publikclip_repo = old_repo

    c = _camp_with_on_screen(
        'Choose from "Exact Line One" or "Exact Line Two"',
        cid="vy12-old-block",
    )
    db.save_campaign(env.conn, c, status="active")

    why = loop.campaign_block(env.conn, c, cfg=env.cfg)
    assert why is not None and "engine does not support" in why and "required_hooks" in why

    src_video = tmp_path / "source.mp4"
    src_video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
    sha = "b" * 64
    source = Source(campaign_id=c.id, path=str(src_video), sha256=sha)
    db.save_source(env.conn, source)

    called = []
    monkeypatch.setattr(clip, "_run_pipeline", lambda *a, **kw: called.append(1))

    result = clip.run(env.conn, env.cfg, source, c)
    assert result == []
    assert called == [], "clip.run must never invoke an old engine lacking required_hooks"
    assert db.kv_get(env.conn, f"noclip:{sha}") is None, "old-engine refusal must not write a permanent noclip verdict"
    log_path = env.cfg.logs_dir / "loop.jsonl"
    if log_path.exists():
        log_text = log_path.read_text(encoding="utf-8")
        assert "required_hooks" in log_text or "engine" in log_text.lower()

    # With new engine, campaign_block clears the missing-option block
    new_repo = _make_fake_engine_repo(
        tmp_path / "new_run", fields=["title", "hook_overlay", "required_hooks", "hook_must_contain"]
    )
    env.cfg.publikclip_repo = new_repo
    why_new = loop.campaign_block(env.conn, c, cfg=env.cfg)
    assert why_new is None or "engine does not support" not in why_new


# ---------------------------------------------------------------------------
# 4. VY12(d): Pre-post verification (hook_text_problem, clip.run, loop, post)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "recorded, should_pass",
    [
        ("Wait until the end", True),
        ("  Wait   until  the   end  ", True),
        ("Nobody talks about this.", True),
        # Almost-right lines MUST fail for closed list
        ("wait until the end", False),          # different case
        ("Wait Until The End", False),          # title case instead of exact
        ("Wait until the end.", False),         # extra full stop
        ("Nobody talks about this", False),     # missing full stop
        ("Wait until the very end", False),     # extra word
        ("Wait until the end!", False),         # wrong punctuation
        ("", False),
        (None, False),
    ],
)
def test_vy12d_hook_text_problem_closed_list_exact_vs_almost_right(recorded, should_pass):
    c = _camp_with_on_screen('Use one of "Wait until the end" / "Nobody talks about this."')
    prob = requirements.hook_text_problem(recorded, c)
    if should_pass:
        assert prob is None, f"expected pass for {recorded!r}, got {prob!r}"
    else:
        assert prob is not None and prob.startswith("required on-screen hook:"), (
            f"expected refusal starting with 'required on-screen hook:' for {recorded!r}, got {prob!r}"
        )


@pytest.mark.parametrize(
    "recorded, should_pass",
    [
        ("Why Acme AI changed hiring", True),
        ("ACME AI broke the benchmark", True),
        ("Everyone is asking about acme ai.", True),
        ("Why Acme changed hiring", False),       # almost right (missing AI)
        ("MyAcmeAI tool demo", False),            # embedded token, not phrase
        ("MyAcme AI tool demo", False),           # substring without leading word boundary
        ("Random unrelated headline", False),
        ("", False),
        (None, False),
    ],
)
def test_vy12d_hook_text_problem_must_contain(recorded, should_pass):
    c = _camp_with_on_screen('Show "Acme AI" in the first 3 seconds')
    prob = requirements.hook_text_problem(recorded, c)
    if should_pass:
        assert prob is None, f"expected pass for {recorded!r}, got {prob!r}"
    else:
        assert prob is not None and prob.startswith("required on-screen hook:"), (
            f"expected refusal for {recorded!r}, got {prob!r}"
        )


def test_vy12d_hook_text_problem_none_when_no_rule():
    c = _camp_with_on_screen("", brief="Normal brief with no required hook list.")
    assert requirements.hook_text_problem("", c) is None
    assert requirements.hook_text_problem(None, c) is None
    assert requirements.hook_text_problem("Anything goes", c) is None


def test_vy12d_clip_run_excludes_wrong_hook_and_keeps_exact_hook(make_env, tmp_path: Path, monkeypatch):
    env = make_env(loop_accounts())
    new_repo = _make_fake_engine_repo(
        tmp_path / "eng_ok", fields=["title", "hook_overlay", "required_hooks", "hook_must_contain"]
    )
    env.cfg.publikclip_repo = new_repo

    c = _camp_with_on_screen(
        'Use one of "Wait until the end" / "Nobody talks about this."',
        cid="vy12-clip-run",
    )
    db.save_campaign(env.conn, c, status="active")
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    source = Source(campaign_id=c.id, path=str(src_video), sha256="c" * 64)
    db.save_source(env.conn, source)

    _install_fake_pipeline_with_hooks(
        monkeypatch,
        env,
        tmp_path,
        [
            "Wait until the end",       # exact match -> kept ready
            "Wait until the end.",      # extra full stop -> excluded
            "wait until the end",       # wrong case -> excluded
        ],
    )
    saved = clip.run(env.conn, env.cfg, source, c)
    assert len(saved) == 1
    rows = env.rows("SELECT id, status, json FROM clips WHERE campaign_id=? ORDER BY id", (c.id,))
    ready_rows = [r for r in rows if r[1] == "ready"]
    excl_rows = [r for r in rows if r[1] == "excluded"]
    assert len(ready_rows) == 1
    assert len(excl_rows) == 2
    for cid_row, _st, raw_json in excl_rows:
        data = json.loads(raw_json or "{}")
        reason = data.get("exclude_reason") or db.kv_get(env.conn, f"exclude_reason:{cid_row}") or ""
        assert "required on-screen hook:" in str(reason)


def test_vy12d_clip_run_excludes_missing_phrase_and_returns_empty_when_all_fail(
    make_env, tmp_path: Path, monkeypatch
):
    env = make_env(loop_accounts())
    new_repo = _make_fake_engine_repo(
        tmp_path / "eng_ok_phrase", fields=["title", "hook_overlay", "required_hooks", "hook_must_contain"]
    )
    env.cfg.publikclip_repo = new_repo

    c = _camp_with_on_screen('Show "Acme AI" in the first 3 seconds', cid="vy12-clip-phrase")
    db.save_campaign(env.conn, c, status="active")
    src_video = tmp_path / "src_p.mp4"
    src_video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    source = Source(campaign_id=c.id, path=str(src_video), sha256="d" * 64)
    db.save_source(env.conn, source)

    _install_fake_pipeline_with_hooks(
        monkeypatch,
        env,
        tmp_path,
        [
            "Why Acme changed everything",   # missing AI -> excluded
            "Unrelated hook line",           # missing Acme AI -> excluded
        ],
        job_id="vy12-job-phrase",
    )
    saved = clip.run(env.conn, env.cfg, source, c)
    assert saved == []
    rows = env.rows("SELECT id, status, json FROM clips WHERE campaign_id=? ORDER BY id", (c.id,))
    assert len(rows) == 2
    for cid_row, status, raw_json in rows:
        assert status == "excluded"
        data = json.loads(raw_json or "{}")
        reason = data.get("exclude_reason") or db.kv_get(env.conn, f"exclude_reason:{cid_row}") or ""
        assert "required on-screen hook:" in str(reason)


def test_vy12d_loop_post_stage_holds_clip_with_wrong_recorded_hook(make_env, tmp_path: Path, monkeypatch, public):
    public.result = False
    env = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    c = _camp_with_on_screen(
        'Use one of "Wait until the end" / "Nobody talks about this."',
        cid="vy12-loop-hold",
        required_tags=["#promo", "#ad"],
        required_mentions=["@brand"],
    )
    pick_campaign(env, c, status="picked")

    video = tmp_path / "bad-hook-clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(
        env,
        campaign_id=c.id,
        path=video,
        platform="instagram",
        hook="Wait until the end.",  # extra full stop violates closed list
        title="Wait until the end.",
        candidates=["#podcast", "#startup", "#founder", "#business", "#mindset"],
    )
    # Also write matching evidence JSON if post_stage reads hook from evidence
    ev = video.with_suffix(".evidence.json")
    ev.write_text(
        json.dumps({"clip_id": cid, "hook_overlay_text": "Wait until the end."}),
        encoding="utf-8",
    )

    spy = install_post_spy(monkeypatch)
    events = loop.post_stage(env.conn, env.cfg, now=MIDDAY)
    assert spy.calls == [], "loop.post_stage must not post a clip whose recorded hook fails VY12"
    log_path = env.cfg.logs_dir / "loop.jsonl"
    log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    combined = json.dumps(events) + "\n" + log_text
    assert "required hook held" in combined


def test_vy12d_post_boundary_refuses_with_failed_safe_and_zero_uploads(make_env, tmp_path: Path, browser):
    accounts = [
        {**a, "channel_id": YT_CHANNEL} if a["platform"] == "youtube" else a
        for a in DEFAULT_ACCOUNTS
    ]
    env = make_env(accounts)
    c = _camp_with_on_screen(
        'Use one of "Wait until the end" / "Nobody talks about this."',
        cid="vy12-post-refuse",
        required_tags=["#promo", "#ad"],
        required_mentions=["@brand"],
    )
    db.save_campaign(env.conn, c, status="active")

    video = tmp_path / "clip-bad-hook.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(
        env,
        campaign_id=c.id,
        path=video,
        platform="instagram",
        hook="wait until the end",  # wrong case
        title="wait until the end",
    )
    ev = video.with_suffix(".evidence.json")
    ev.write_text(
        json.dumps({"clip_id": cid, "hook_overlay_text": "wait until the end"}),
        encoding="utf-8",
    )
    key = f"{cid}:ig1"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,'pending')",
        (cid, "ig1", "instagram", key),
    )
    env.conn.commit()

    res = postmod.post(
        cfg=env.cfg,
        platform="instagram",
        account_id="ig1",
        video_path=str(video),
        caption="wait until the end @brand #promo #ad",
        hashtags=["#promo", "#ad"],
        cover_path=None,
        idempotency_key=key,
    )
    assert res.status == "failed_safe"
    assert res.error is not None and res.error.startswith("required on-screen hook:")
    assert not browser.calls, "browser must never be touched when VY12 refuses at the post boundary"


def test_vy12d_loop_post_stage_allows_valid_exact_hook(
    make_env, tmp_path: Path, monkeypatch, public
):
    public.result = False
    env = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    c = _camp_with_on_screen(
        'Use one of "Wait until the end" / "Nobody talks about this."',
        cid="vy12-loop-ok",
        required_tags=["#promo", "#ad"],
        required_mentions=["@brand"],
    )
    pick_campaign(env, c, status="picked")

    video = tmp_path / "good-hook-clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(
        env,
        campaign_id=c.id,
        path=video,
        platform="instagram",
        hook="Wait until the end",
        title="Wait until the end",
        candidates=["#podcast", "#startup", "#founder", "#business", "#mindset"],
    )
    video.with_suffix(".evidence.json").write_text(
        json.dumps({"clip_id": cid, "hook_overlay_text": "Wait until the end"}),
        encoding="utf-8",
    )

    spy = install_post_spy(monkeypatch)
    loop.post_stage(env.conn, env.cfg, now=MIDDAY)
    assert len(spy.calls) == 1, "valid exact required hook must proceed to post()"


def test_vy12d_loop_post_stage_holds_missing_phrase(
    make_env, tmp_path: Path, monkeypatch, public
):
    public.result = False
    env = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    c = _camp_with_on_screen(
        'Show "Kora Labs" in the first 3 seconds',
        cid="vy12-loop-hold-phrase",
        required_tags=["#promo", "#ad"],
        required_mentions=["@brand"],
    )
    pick_campaign(env, c, status="picked")
    video = tmp_path / "bad-phrase-clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(
        env,
        campaign_id=c.id,
        path=video,
        platform="instagram",
        hook="Founder explains the growth loop",
        title="Founder explains the growth loop",
        candidates=["#podcast", "#startup", "#founder", "#business", "#mindset"],
    )
    video.with_suffix(".evidence.json").write_text(
        json.dumps({"clip_id": cid, "hook_overlay_text": "Founder explains the growth loop"}),
        encoding="utf-8",
    )
    spy = install_post_spy(monkeypatch)
    events = loop.post_stage(env.conn, env.cfg, now=MIDDAY)
    assert spy.calls == []
    log_path = env.cfg.logs_dir / "loop.jsonl"
    log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    assert "required hook held" in (json.dumps(events) + "\n" + log_text)


def test_vy12d_post_boundary_refuses_missing_phrase(make_env, tmp_path: Path, browser):
    accounts = [
        {**a, "channel_id": YT_CHANNEL} if a["platform"] == "youtube" else a
        for a in DEFAULT_ACCOUNTS
    ]
    env = make_env(accounts)
    c = _camp_with_on_screen(
        'Show "Acme AI" in the first 3 seconds',
        cid="vy12-post-refuse-phrase",
        required_tags=["#promo", "#ad"],
        required_mentions=["@brand"],
    )
    db.save_campaign(env.conn, c, status="active")

    video = tmp_path / "clip-bad-phrase.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(
        env,
        campaign_id=c.id,
        path=video,
        platform="instagram",
        hook="Why founders skip meetings",
        title="Why founders skip meetings",
    )
    video.with_suffix(".evidence.json").write_text(
        json.dumps({"clip_id": cid, "hook_overlay_text": "Why founders skip meetings"}),
        encoding="utf-8",
    )
    key = f"{cid}:ig1"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,'pending')",
        (cid, "ig1", "instagram", key),
    )
    env.conn.commit()

    res = postmod.post(
        cfg=env.cfg,
        platform="instagram",
        account_id="ig1",
        video_path=str(video),
        caption="Why founders skip meetings @brand #promo #ad",
        hashtags=["#promo", "#ad"],
        cover_path=None,
        idempotency_key=key,
    )
    assert res.status == "failed_safe"
    assert res.error is not None and res.error.startswith("required on-screen hook:")
    assert not browser.calls


# ---------------------------------------------------------------------------
# 5. Property test named with VY12 (Hypothesis, fixed seed)
# ---------------------------------------------------------------------------

_WORD = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789\u00e9\u00f1\u00fc",
    min_size=2,
    max_size=10,
).filter(lambda w: any(ch.isalpha() for ch in w))

_HOOK_LINE = st.lists(_WORD, min_size=2, max_size=5).map(lambda ws: " ".join(ws))
_INTRODUCER = st.sampled_from([
    "Use one of",
    "Choose one from",
    "Choose from",
    "Pick one from",
    "Pick from",
    "Select one of these",
    "Use one of the following",
])
_SEP = st.sampled_from([" / ", ", ", "; ", " or ", "\n- "])
_QUOTES = st.sampled_from([('"', '"'), ("\u201c", "\u201d")])


@seed(SEED)
@_prop(60)
@given(
    hooks=st.lists(_HOOK_LINE, min_size=2, max_size=5, unique_by=lambda s: s.lower()),
    intro=_INTRODUCER,
    sep=_SEP,
    qpair=_QUOTES,
)
def test_vy12_property_closed_list_roundtrip_and_exact_check(hooks, intro, sep, qpair):
    lq, rq = qpair
    quoted = [f"{lq}{h}{rq}" for h in hooks]
    if sep == "\n- ":
        text = f"{intro}:\n- " + "\n- ".join(quoted)
    else:
        text = f"{intro} " + sep.join(quoted)

    c = _camp_with_on_screen(text, cid="vy12-prop-list")
    r, p = requirements.on_screen_hook_rules(c)
    expected = [_norm_ws(h) for h in hooks]
    assert r == expected
    assert p == ""

    # Every exact item (and whitespace-padded variant) passes
    for item in expected:
        assert requirements.hook_text_problem(item, c) is None
        padded = "  " + "   ".join(item.split()) + "  "
        assert requirements.hook_text_problem(padded, c) is None

        # Trailing full stop mutation (when not in R) must be refused
        with_dot = item + "."
        if with_dot not in expected:
            prob = requirements.hook_text_problem(with_dot, c)
            assert prob is not None and prob.startswith("required on-screen hook:")

        # Case-flipped mutation (when it actually changes the string and is not in R) must be refused
        swapped = item.swapcase()
        if swapped != item and swapped not in expected:
            prob = requirements.hook_text_problem(swapped, c)
            assert prob is not None and prob.startswith("required on-screen hook:")


_PHRASE = st.lists(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=3, max_size=8),
    min_size=1,
    max_size=3,
).map(lambda ws: " ".join(ws))


@seed(SEED + 1)
@_prop(50)
@given(
    phrase=_PHRASE,
    template=st.sampled_from([
        'Show "{p}" in the first 3 seconds.',
        'Display \u201c{p}\u201d in the first three seconds.',
        'Hook text must contain "{p}".',
        'Headline must include "{p}".',
    ]),
    prefix=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=6), min_size=1, max_size=2),
    suffix=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=6), min_size=1, max_size=2),
)
def test_vy12_property_must_contain_phrase_check(phrase, template, prefix, suffix):
    c = _camp_with_on_screen(template.format(p=phrase), cid="vy12-prop-phrase")
    r, p = requirements.on_screen_hook_rules(c)
    assert r == []
    assert p == phrase

    good = f"{' '.join(prefix)} {phrase.swapcase()} {' '.join(suffix)}"
    assert requirements.hook_text_problem(good, c) is None

    # A string guaranteed not to contain the phrase must fail
    unrelated = "zzz111 yyy222 xxx333"
    if phrase.lower() not in unrelated:
        prob = requirements.hook_text_problem(unrelated, c)
        assert prob is not None and prob.startswith("required on-screen hook:")
