"""Spec tests for Sections 1 to 3 of ROUND-SPEC.md:
- Section 1: Mid-clip wordless cap (MID_WORDLESS_MAX_S = 3.0, MID_WORDLESS_KEEP_S = 1.0,
  why="wordless_trimmed", with and without a curve, event never capped, share_cap guard)
- Section 2: Re-anchor skips with why="rejected" carry candidate rejection reasons
- Section 3: storyline_edits reflects the final outcome after later stage rejections

Written from ROUND-SPEC.md and existing test helpers only.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile.hook import evaluate_hook
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_hook_reanchor_quality import (
    SPONSOR_STRONG,
    STRONG_FOLLOW,
    STRONG_HOOK,
    STRONG_QUESTION,
    _dead_air_prefix,
    make_span_words,
)
from tests.test_storyline_edits_record import (
    _assert_edit_record_shape,
    _clean_moment,
    _storyline_units,
)
from tests.test_tighten_fourth_pass import (
    _curve_with_arousal,
    _run_stage,
    _two_second_clean_opener,
)
from tests.test_tighten_partial import _make_curve, _make_words, _pf, _tighten
from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    SECOND_FOLLOW,
    SECOND_HOOK,
    SECOND_THIRD,
    _FakeSpokenClient,
    _clean_four_sentences,
    _last_sentence_index_per_clip,
    _score_clip,
    make_sentence,
)
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _storyline_ids_in_prompt(prompt: str) -> set[int]:
    """Identify clip indices whose prompt header block marks them as storyline units."""
    ids: set[int] = set()
    blocks = re.split(r"===\s*Clip\s+(\d+)\b([^=]*)===", prompt)
    # blocks = [preamble, idx0, header_rest0, body0, idx1, header_rest1, body1, ...]
    for i in range(1, len(blocks) - 2, 3):
        cid = int(blocks[i])
        header_and_body = (blocks[i + 1] + " " + blocks[i + 2]).lower()
        if "storyline" in header_and_body:
            ids.add(cid)
    return ids


class _StorylineRejectClient(_FakeSpokenClient):
    """Subclass of _FakeSpokenClient that can force plan, muted-pass, or originality
    rejection on storyline units (or specific storyline units by order)."""

    def __init__(
        self,
        *,
        edits: list[dict] | None = None,
        keep_pauses: list[str] | None = None,
        plan_overrides_by_story_order: dict[int, dict] | None = None,
        muted_reject_story_orders: set[int] | None = None,
    ):
        super().__init__(keep_pauses=keep_pauses, edits=edits)
        self.plan_overrides_by_story_order = plan_overrides_by_story_order or {}
        self.muted_reject_story_orders = muted_reject_story_orders or set()
        self.storyline_unit_ids: list[int] = []

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        self.calls.append((prompt, schema))
        props = (schema or {}).get("properties") or {}

        if "edits" in props:
            return {"edits": copy.deepcopy(self.edits)}

        if "clips" in props:
            item_props = ((props["clips"].get("items") or {}).get("properties") or {})
            if "sendability" in item_props:
                last_by_clip = _last_sentence_index_per_clip(prompt)
                story_ids = sorted(_storyline_ids_in_prompt(prompt))
                if not self.storyline_unit_ids:
                    self.storyline_unit_ids = list(story_ids)
                clips_out = []
                for cid in sorted(last_by_clip):
                    entry = self._plan_entry(cid, last_by_clip[cid])
                    if cid in self.storyline_unit_ids:
                        order_pos = self.storyline_unit_ids.index(cid)
                        if order_pos in self.plan_overrides_by_story_order:
                            entry.update(self.plan_overrides_by_story_order[order_pos])
                    clips_out.append({"index": cid, **entry})
                return {"clips": clips_out}

            if "understandable" in item_props:
                muted_ids = [int(m.group(1)) for m in re.finditer(r"Clip\s+(\d+):", prompt)] or [0]
                reject_ids = {
                    self.storyline_unit_ids[pos]
                    for pos in self.muted_reject_story_orders
                    if pos < len(self.storyline_unit_ids)
                }
                return {
                    "clips": [
                        {
                            "index": cid,
                            "understandable": cid not in reject_ids,
                            "reason": "unclear without setup" if cid in reject_ids else "clear",
                            "rewrite": "",
                        }
                        for cid in muted_ids
                    ]
                }

        if "sendability" in props:
            last_by_clip = _last_sentence_index_per_clip(prompt)
            payoff = next(iter(last_by_clip.values()), 2)
            entry = self._plan_entry(0, payoff)
            if _storyline_ids_in_prompt(prompt) and 0 in self.plan_overrides_by_story_order:
                entry.update(self.plan_overrides_by_story_order[0])
            return entry

        return {}


def _run_stage_with_client(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve: dict,
    *,
    client: _FakeSpokenClient,
    events: list[dict] | None = None,
    autoclip_opts: dict | None = None,
    media_path: Path | None = None,
    run_tag: str = "run",
) -> dict:
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
    )

    if media_path is None:
        media = sub / "game_show.mp4"
        media.write_bytes(b"")
    else:
        media = media_path

    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(_curve_with_arousal(curve)))

    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    word_end = float(words[-1]["end"]) if words else duration
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": words}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}],
        },
        "events": {"timeline": list(events or []), "curves_path": str(curves_path)},
        "candidates": {
            "candidates": [
                {"start": c["start"], "end": c["end"], "curve_score": 0.8, "channel_scores": {}}
                for c in clips
            ]
        },
        "score": {"clips": clips},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    out = AutoclipStage().run(ctx)
    return out


def _run_stage_via_queue(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    curve: dict,
    *,
    client: _FakeSpokenClient,
    autoclip_opts: dict | None = None,
    run_tag: str = "queue_run",
) -> tuple[dict, Path]:
    from tests.test_tighten_render import _FixedStage

    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
    )

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    duration = max(max(c["end"] for c in clips) + 5.0, 45.0)
    curves_path = sub / "curves.json"
    curves_path.write_text(json.dumps(_curve_with_arousal(curve)))

    opts = {
        "min_length_s": 8.0,
        "max_clips": 4,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    word_end = float(words[-1]["end"]) if words else duration
    stages = [
        _FixedStage(
            "ingest",
            {
                "media_path": str(media),
                "title": "Game Show Live",
                "probe": {"duration_sec": duration, "width": 1280, "height": 720},
            },
        ),
        _FixedStage(
            "asr",
            {
                "mode": "speech",
                "segments": [{"start": 0.0, "end": word_end, "words": words}],
                "word_count": len(words),
            },
        ),
        _FixedStage(
            "diarize",
            {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        ),
        _FixedStage("events", {"timeline": [], "curves_path": str(curves_path)}),
        _FixedStage(
            "candidates",
            {
                "candidates": [
                    {"start": c["start"], "end": c["end"], "curve_score": 0.8, "channel_scores": {}}
                    for c in clips
                ]
            },
        ),
        _FixedStage("score", {"clips": clips}),
        AutoclipStage(),
    ]
    results = queue.run_stages(job, stages, lambda *_a: None)
    out_path = job.dir / "autoclip.json"
    return results["autoclip"], out_path


def _rejected_storyline_entry(out: dict) -> tuple[str, dict]:
    """Find the rejected entry corresponding to a storyline unit."""
    for uid, rec in out["rejected"].items():
        if rec.get("kind") == "storyline":
            return str(uid), rec
    # Fallback: storyline units receive ids after single clip indices (0..N-1).
    for uid in sorted(out["rejected"], key=lambda k: int(k)):
        rec = out["rejected"][uid]
        if rec.get("reasons"):
            return str(uid), rec
    raise AssertionError(f"no rejected storyline unit found in {out['rejected']}")


# ---------------------------------------------------------------------------
# Section 1: Mid-clip wordless cap (MID_WORDLESS_MAX_S = 3.0, MID_WORDLESS_KEEP_S = 1.0)
# ---------------------------------------------------------------------------


def test_sec1_constants():
    t = _tighten()
    assert getattr(t, "MID_WORDLESS_MAX_S", None) == pytest.approx(3.0)
    assert getattr(t, "MID_WORDLESS_KEEP_S", None) == pytest.approx(1.0)


def test_sec1_expected_real_case_10405s_loud_pause_cut_to_1s():
    t = _tighten()
    # Real-footage finding: 10.405 s flat music bed (-25 dBFS) from 1027.97 to 1038.375.
    # Window [1015.0, 1050.0] (35.0 s, 35% share cap = 12.25 s >= 9.405 s).
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    words = _make_words([
        ("before", 1015.0, 1027.97),
        ("after", 1038.375, 1050.0),
    ])
    curve = _make_curve(1055.0, grid_sec=0.1, default_rms=amp_minus_25)
    pauses = t.find_pauses(words, 1015.0, 1050.0)
    assert len(pauses) == 1
    assert pauses[0].start == pytest.approx(1027.97)
    assert pauses[0].end == pytest.approx(1038.375)

    plan = t.plan_cuts(pauses, 1015.0, 1050.0, curve=curve)
    p0 = plan.pauses[0]
    assert _pf(p0, "kept") is False
    assert _pf(p0, "why") == "wordless_trimmed"
    assert len(plan.cuts) == 1
    assert list(plan.cuts[0]) == pytest.approx([1028.47, 1037.875])
    pj = p0.to_json()
    assert pj["kept"] is False
    assert pj["why"] == "wordless_trimmed"
    assert pj["cuts"] == [[1028.47, 1037.875]]
    assert "cut" not in pj
    assert plan.removed_s == pytest.approx(9.405)

    remapped = t.remap_words(words, plan)
    assert remapped[1]["start"] - remapped[0]["end"] == pytest.approx(1.0)


def test_sec1_exact_3_0s_kept_vs_3_1s_and_3_5s_wordless_trimmed():
    t = _tighten()
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    # p1 [3.0, 6.0]: exact 3.0 s (not above MID_WORDLESS_MAX_S) -> stays not_silent.
    # p2 [8.0, 11.1]: 3.1 s (> 3.0) -> wordless_trimmed to [8.5, 10.6].
    # p3 [14.0, 17.5]: 3.5 s (> 3.0, second real-footage case) -> wordless_trimmed to [14.5, 17.0].
    words = _make_words([
        ("w0", 0.0, 3.0),
        ("w1", 6.0, 8.0),
        ("w2", 11.1, 14.0),
        ("w3", 17.5, 25.0),
    ])
    curve = _make_curve(27.0, grid_sec=0.1, default_rms=amp_minus_25)
    plan = t.plan_cuts(t.find_pauses(words, 0.0, 25.0), 0.0, 25.0, curve=curve)

    p1, p2, p3 = plan.pauses
    assert _pf(p1, "kept") is True
    assert _pf(p1, "why") == "not_silent"
    assert "cuts" not in p1.to_json()

    assert _pf(p2, "kept") is False
    assert _pf(p2, "why") == "wordless_trimmed"
    assert p2.to_json()["cuts"] == [[8.5, 10.6]]

    assert _pf(p3, "kept") is False
    assert _pf(p3, "why") == "wordless_trimmed"
    assert p3.to_json()["cuts"] == [[14.5, 17.0]]

    assert len(plan.cuts) == 2
    assert list(plan.cuts[0]) == pytest.approx([8.5, 10.6])
    assert list(plan.cuts[1]) == pytest.approx([14.5, 17.0])
    assert plan.removed_s == pytest.approx(2.1 + 2.5)


def test_sec1_planned_pause_above_3s_with_and_without_curve():
    t = _tighten()
    words = _make_words([("a", 0.0, 3.0), ("b", 7.0, 16.0)])
    pauses = t.find_pauses(words, 0.0, 16.0)

    # A) With a loud curve + short 0.8 s silent dip (<= 1.1 s, so per-pause rule gives planned).
    curve = _make_curve(18.0, grid_sec=0.1, default_rms=0.1, spans=[(4.0, 4.8, 0.0)])
    plan_curve = t.plan_cuts(pauses, 0.0, 16.0, keep_ids=("p1",), curve=curve)
    pc = plan_curve.pauses[0]
    assert _pf(pc, "kept") is False
    assert _pf(pc, "why") == "wordless_trimmed"
    assert pc.to_json()["cuts"] == [[3.5, 6.5]]
    assert len(plan_curve.cuts) == 1
    assert list(plan_curve.cuts[0]) == pytest.approx([3.5, 6.5])

    # B) Without a curve (curve=None and empty curve): planned pause > 3.0 s is capped.
    for empty_curve in (None, {}, {"grid_sec": 0.1, "rms": []}):
        plan_noc = t.plan_cuts(pauses, 0.0, 16.0, keep_ids=("p1",), curve=empty_curve)
        pn = plan_noc.pauses[0]
        assert _pf(pn, "kept") is False
        assert _pf(pn, "why") == "wordless_trimmed"
        assert pn.to_json()["cuts"] == [[3.5, 6.5]]
        assert len(plan_noc.cuts) == 1
        assert list(plan_noc.cuts[0]) == pytest.approx([3.5, 6.5])

    # C) Without a curve, loudness callable returns -25 dBFS (not_silent) on 4.0 s pause -> capped.
    plan_loud = t.plan_cuts(pauses, 0.0, 16.0, loudness=lambda _a, _b: -25.0)
    pl = plan_loud.pauses[0]
    assert _pf(pl, "kept") is False
    assert _pf(pl, "why") == "wordless_trimmed"
    assert pl.to_json()["cuts"] == [[3.5, 6.5]]
    assert len(plan_loud.cuts) == 1
    assert list(plan_loud.cuts[0]) == pytest.approx([3.5, 6.5])


def test_sec1_planned_trimmed_remaining_above_3s_replaced_vs_exact_3s_kept():
    t = _tighten()

    # A) Planned pause [3.0, 10.0] (7.0 s) with two silent runs -> planned_trimmed removes 2.1 s,
    # leaving 4.9 s (> 3.0 s) -> cuts replaced by single cut [3.5, 9.5], why="wordless_trimmed".
    words_over = _make_words([("a", 0.0, 3.0), ("b", 10.0, 22.0)])
    curve_over = _make_curve(
        24.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(3.4, 4.9, 0.0), (5.5, 6.4, 0.0), (7.0, 9.2, 0.0)],
    )
    plan_over = t.plan_cuts(
        t.find_pauses(words_over, 0.0, 22.0),
        0.0,
        22.0,
        keep_ids=("p1",),
        curve=curve_over,
    )
    po = plan_over.pauses[0]
    assert _pf(po, "kept") is False
    assert _pf(po, "why") == "wordless_trimmed"
    assert len(plan_over.cuts) == 1
    assert list(plan_over.cuts[0]) == pytest.approx([3.5, 9.5])
    assert po.to_json()["cuts"] == [[3.5, 9.5]]
    assert "cut" not in po.to_json()
    assert plan_over.removed_s == pytest.approx(6.0)

    # B) Planned pause [3.0, 7.5] (4.5 s) with silent run [4.0, 6.3] (2.3 s -> cut [4.4, 5.9], 1.5 s).
    # Remaining length is 4.5 - 1.5 = 3.0 s (== MID_WORDLESS_MAX_S, not above) -> stays planned_trimmed.
    words_eq = _make_words([("a", 0.0, 3.0), ("b", 7.5, 18.0)])
    curve_eq = _make_curve(19.0, grid_sec=0.1, default_rms=0.1, spans=[(4.0, 6.3, 0.0)])
    plan_eq = t.plan_cuts(
        t.find_pauses(words_eq, 0.0, 18.0),
        0.0,
        18.0,
        keep_ids=("p1",),
        curve=curve_eq,
    )
    pe = plan_eq.pauses[0]
    assert _pf(pe, "kept") is True
    assert _pf(pe, "why") == "planned_trimmed"
    assert len(plan_eq.cuts) == 1
    assert list(plan_eq.cuts[0]) == pytest.approx([4.4, 5.9])
    assert pe.to_json()["cuts"] == [[4.4, 5.9]]


def test_sec1_share_cap_can_undo_wordless_trimmed():
    t = _tighten()

    # A) Single wordless_trimmed cut exceeding 35% of window -> undone with why="share_cap".
    # Window [0.0, 12.0] -> cap = 4.20 s. Loud pause [3.0, 9.0] -> cut [3.5, 8.5] = 5.0 s > 4.20 s.
    w_single = _make_words([("a", 0.0, 3.0), ("b", 9.0, 12.0)])
    c_single = _make_curve(14.0, grid_sec=0.1, default_rms=0.1)
    plan_single = t.plan_cuts(t.find_pauses(w_single, 0.0, 12.0), 0.0, 12.0, curve=c_single)
    ps = plan_single.pauses[0]
    assert _pf(ps, "kept") is True
    assert _pf(ps, "why") == "share_cap"
    assert plan_single.cuts == []
    assert plan_single.removed_s == pytest.approx(0.0)
    assert "cuts" not in ps.to_json()

    # B) Multi-pause window [0.0, 20.0] (cap = 7.0 s):
    # p1 [3.0, 7.0] loud -> wordless_trimmed cut [3.5, 6.5] (3.0 s, shorter).
    # p2 [9.0, 15.0] silent -> regular cut [9.12, 14.88] (5.76 s, longer).
    # Total = 8.76 s > 7.0 s -> shorter cut (p1) undone as share_cap; p2 stays cut.
    w_multi = _make_words([("a", 0.0, 3.0), ("mid", 7.0, 9.0), ("b", 15.0, 20.0)])
    c_multi = _make_curve(22.0, grid_sec=0.1, default_rms=0.1, spans=[(9.0, 15.0, 0.0)])
    plan_multi = t.plan_cuts(t.find_pauses(w_multi, 0.0, 20.0), 0.0, 20.0, curve=c_multi)
    assert [_pf(p, "kept") for p in plan_multi.pauses] == [True, False]
    assert [_pf(p, "why") for p in plan_multi.pauses] == ["share_cap", "cut"]
    assert "cuts" not in plan_multi.pauses[0].to_json()
    assert len(plan_multi.cuts) == 1
    assert list(plan_multi.cuts[0]) == pytest.approx([9.12, 14.88])


def test_sec1_stage_integration_real_case_10405s_music_bed(tmp_path, monkeypatch):
    # Spoken clip starting at 1015.0 with > 12 s of clean speech, then exact 10.405 s loud
    # music-bed gap [1027.97, 1038.375], then clean closing speech so window >= 35 s (share cap ok).
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    s0, t0 = make_sentence(CLEAN_HOOK, 1015.0)
    s1, t1 = make_sentence(CLEAN_FOLLOW, round(t0 + 0.10, 4))
    s2, t2 = make_sentence(CLEAN_THIRD, round(t1 + 0.10, 4))
    # Place final word before gap ending at exact 1027.97.
    bridge = [{"word": "now.", "start": round(t2 + 0.10, 4), "end": 1027.97, "_seg": 0}]
    assert bridge[0]["end"] - bridge[0]["start"] < 1.0 or bridge[0]["start"] < 1027.97
    if bridge[0]["end"] - bridge[0]["start"] >= 1.0:
        # Keep bridge word short (< LONG_WORD_S = 1.0) by adding a short sentence before it.
        extra, te = make_sentence("Watch closely right here on stage.", round(t2 + 0.10, 4))
        gap_fill_start = max(round(te + 0.08, 4), 1027.60)
        bridge = extra + [{"word": "now.", "start": gap_fill_start, "end": 1027.97, "_seg": 0}]
    after_words, end_t = _clean_four_sentences(1038.375)
    words = s0 + s1 + s2 + bridge + after_words
    clip_end = round(end_t + 0.2, 4)
    assert clip_end - 1015.0 >= 35.0

    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=amp_minus_25)
    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(1015.0, clip_end)],
        curve,
        autoclip_opts={
            "tighten": True,
            "length_bucket": "25-45",
            "min_length_s": 10.0,
            "max_length_s": 60.0,
        },
        run_tag="sec1_stage_10405",
    )
    assert "0" not in out["rejected"]
    unit = out["units"]["0"]
    tight = unit["tightening"]
    matches = [p for p in tight["pauses"] if abs(p["start"] - 1027.97) < 0.05]
    assert len(matches) == 1
    p_mid = matches[0]
    assert p_mid["kept"] is False
    assert p_mid["why"] == "wordless_trimmed"
    assert p_mid["cuts"] == [[1028.47, 1037.875]]
    assert tight["cuts_n"] >= 1
    assert tight["removed_s"] >= 9.40


# Controls for Section 1 (must pass both before and after implementation)


def test_sec1_control_2_9s_loud_pause_stays_not_silent():
    t = _tighten()
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    words = _make_words([("a", 0.0, 3.0), ("b", 5.9, 14.0)])
    pauses = t.find_pauses(words, 0.0, 14.0)
    assert pauses[0].dur == pytest.approx(2.9)

    # With loud curve
    curve = _make_curve(16.0, grid_sec=0.1, default_rms=amp_minus_25)
    plan_c = t.plan_cuts(pauses, 0.0, 14.0, curve=curve)
    assert _pf(plan_c.pauses[0], "kept") is True
    assert _pf(plan_c.pauses[0], "why") == "not_silent"
    assert plan_c.cuts == []
    assert "cuts" not in plan_c.pauses[0].to_json()

    # Without curve, loudness callable
    plan_l = t.plan_cuts(pauses, 0.0, 14.0, loudness=lambda _a, _b: -25.0)
    assert _pf(plan_l.pauses[0], "kept") is True
    assert _pf(plan_l.pauses[0], "why") == "not_silent"
    assert plan_l.cuts == []


def test_sec1_control_event_pause_never_capped():
    t = _tighten()
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    words = _make_words([
        ("before", 1015.0, 1027.97),
        ("after", 1038.375, 1050.0),
    ])
    pauses = t.find_pauses(words, 1015.0, 1050.0)
    laugh = [{"type": "laugh", "start": 1028.0, "end": 1034.0}]
    curve = _make_curve(1055.0, grid_sec=0.1, default_rms=amp_minus_25)

    for kw in ({"curve": curve}, {"loudness": lambda _a, _b: -25.0}):
        plan = t.plan_cuts(pauses, 1015.0, 1050.0, events=laugh, **kw)
        p0 = plan.pauses[0]
        assert _pf(p0, "kept") is True
        assert _pf(p0, "why") == "event"
        assert plan.cuts == []
        assert "cuts" not in p0.to_json()


def test_sec1_control_short_planned_pause_stays_planned():
    t = _tighten()
    words = _make_words([
        ("w0", 0.0, 3.0),
        ("w1", 4.0, 7.0),   # p1 [3.0, 4.0] = 1.0 s
        ("w2", 9.9, 16.0),  # p2 [7.0, 9.9] = 2.9 s
    ])
    pauses = t.find_pauses(words, 0.0, 16.0)
    curve = _make_curve(18.0, grid_sec=0.1, default_rms=0.1)

    for kw in ({"curve": curve}, {}):
        plan = t.plan_cuts(pauses, 0.0, 16.0, keep_ids=("p1", "p2"), **kw)
        assert [_pf(p, "kept") for p in plan.pauses] == [True, True]
        assert [_pf(p, "why") for p in plan.pauses] == ["planned", "planned"]
        assert plan.cuts == []


def test_sec1_control_tightening_off_unchanged(tmp_path, monkeypatch):
    amp_minus_25 = 10.0 ** (-25.0 / 20.0)
    s0, t0 = make_sentence(CLEAN_HOOK, 1015.0)
    s1, t1 = make_sentence(CLEAN_FOLLOW, round(t0 + 0.10, 4))
    s2, t2 = make_sentence(CLEAN_THIRD, round(t1 + 0.10, 4))
    after_a, t3 = make_sentence(CLEAN_FOURTH, round(t2 + 10.405, 4))
    after_b, end_t = make_sentence(SECOND_FOLLOW, round(t3 + 0.10, 4))
    words = s0 + s1 + s2 + after_a + after_b
    clip_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip_end + 5.0, grid_sec=0.1, default_rms=amp_minus_25)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(1015.0, clip_end)],
        curve,
        autoclip_opts={
            "tighten": False,
            "length_bucket": "25-45",
            "min_length_s": 10.0,
            "max_length_s": 60.0,
        },
        run_tag="sec1_ctrl_off",
    )
    assert "0" not in out["rejected"]
    unit = out["units"]["0"]
    assert "tightening" not in unit
    assert unit["start"] == pytest.approx(1015.0, abs=0.05)


# ---------------------------------------------------------------------------
# Section 2: Re-anchor skips say why
# ---------------------------------------------------------------------------


def test_sec2_evaluate_hook_rejected_skip_carries_reasons_single_and_multiple():
    s0 = _dead_air_prefix(0.0)
    # Candidate 1 at 1.5: sponsor_read only (single rejection reason).
    c1, t1 = make_sentence(SPONSOR_STRONG, 1.5)
    ev1 = evaluate_hook(s0 + c1, 1.5, 28.0, min_length_s=None)
    assert ev1.rejected is True
    assert ev1.reasons == ["sponsor_read"]

    # Candidate 2 at 4.4: sponsor phrase with a 1.0 s dead-air gap inside its first 2 s
    # -> rejected for BOTH dead_air_first_2s and sponsor_read!
    c2_start = round(max(t1 + 0.1, 4.4), 2)
    c2_a = make_span_words(["This", "episode"], c2_start, round(c2_start + 0.4, 4))
    c2_b, t2 = make_sentence(
        "is sponsored by Acme VPN so use code SHOW for twenty percent off today!",
        round(c2_start + 1.4, 4),
    )
    # Candidate 3 past 5.0 s shift cap -> skipped as shift_too_long (NOT rejected).
    c3_start = round(max(t2 + 0.1, 8.0), 2)
    c3, _ = make_sentence(STRONG_HOOK + " " + STRONG_FOLLOW, c3_start)

    words = s0 + c1 + c2_a + c2_b + c3
    ev2 = evaluate_hook(words, c2_start, 28.0, min_length_s=None)
    assert ev2.rejected is True
    assert "dead_air_first_2s" in ev2.reasons
    assert "sponsor_read" in ev2.reasons
    assert len(ev2.reasons) >= 2

    res = evaluate_hook(words, 0.0, 28.0, min_length_s=10.0)
    assert res.rejected is True
    assert res.reanchored is False
    skips = res.to_json()["reanchor_skips"]

    by_start = {entry["start"]: entry for entry in skips}
    assert round(1.5, 3) in by_start
    assert by_start[1.5] == {"start": 1.5, "why": "rejected", "reasons": list(ev1.reasons)}

    c2_key = round(c2_start, 3)
    assert c2_key in by_start
    assert by_start[c2_key] == {
        "start": c2_key,
        "why": "rejected",
        "reasons": list(ev2.reasons),
    }

    # Non-rejected entries stay unchanged (no "reasons" key).
    c3_key = round(c3_start, 3)
    assert c3_key in by_start
    assert by_start[c3_key] == {"start": c3_key, "why": "shift_too_long"}
    assert "reasons" not in by_start[c3_key]


def test_sec2_stage_rejected_skip_carries_choppy_opening_reasons(tmp_path, monkeypatch):
    # Mirrors test_opening_quality.py Part B:
    # Clip 1 starts at 40.0 with 2 silent cuts in first 5 s -> fails choppy_opening.
    # Re-anchor candidate at 44.0 also has 2 silent cuts in its first 5 s -> fails choppy_opening.
    # Next sentence at 48.0 is outside 5.0 s shift cap -> shift_too_long.
    clean_w, clean_end = _clean_four_sentences(2.0)

    a0 = [
        {"word": "Wait", "start": 40.00, "end": 40.45, "_seg": 0},
        {"word": "right", "start": 40.50, "end": 41.00, "_seg": 0},
        {"word": "here", "start": 42.00, "end": 42.45, "_seg": 0},
        {"word": "now!", "start": 42.50, "end": 43.00, "_seg": 0},
    ]
    b_cand_head = [
        {"word": "Nobody", "start": 44.00, "end": 44.45, "_seg": 0},
        {"word": "guessed", "start": 44.50, "end": 45.00, "_seg": 0},
        {"word": "box", "start": 46.00, "end": 46.45, "_seg": 0},
        {"word": "seven!", "start": 46.50, "end": 47.00, "_seg": 0},
    ]
    b_tail, b_end = _clean_four_sentences(48.00)
    b_words = a0 + b_cand_head + b_tail
    b_clip_end = round(b_end + 0.2, 4)
    curve = _make_curve(
        b_clip_end + 5.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (41.0, 42.0, 0.0),
            (43.0, 44.0, 0.0),
            (45.0, 46.0, 0.0),
            (47.0, 48.0, 0.0),
        ],
    )

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + b_words,
        [
            _score_clip(2.0, round(clean_end + 0.2, 4), score=0.9),
            _score_clip(40.0, b_clip_end, score=0.8),
        ],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_stage_choppy",
    )
    assert "1" in out["rejected"]
    assert "choppy_opening" in out["rejected"]["1"]["reasons"]
    skips = out["rejected"]["1"]["hook"]["reanchor_skips"]
    rej_entries = [e for e in skips if e["why"] == "rejected"]
    assert len(rej_entries) >= 1
    assert rej_entries[0]["start"] == pytest.approx(44.0, abs=0.01)
    assert "reasons" in rej_entries[0]
    assert rej_entries[0]["reasons"] == ["choppy_opening"]

    for entry in skips:
        if entry["why"] != "rejected":
            assert set(entry.keys()) == {"start", "why"}


def test_sec2_stage_rejected_skip_carries_dead_air_and_wordless_opening_reasons(
    tmp_path, monkeypatch
):
    # Clip 1 starts at 40.0: 2.04 s speech + 2.20 s loud room-noise gap (42.04..44.24)
    # -> fails wordless_opening (2.20 > 1.8, <= 3.0 so not capped by Section 1).
    # Candidate at 44.24 (shift 4.24 <= 5.0): 0.50 s speech + 2.20 s loud room-noise gap
    # (44.74..46.94) -> fails BOTH dead_air_first_2s (gap starts at 0.5 s < 2.0 s) AND
    # wordless_opening (2.20 > 1.8 s inside first 5.0 s)!
    # Next sentence at 46.94 has shift 6.94 > 5.0 s -> shift_too_long.
    clean_w, clean_end = _clean_four_sentences(2.0)

    c1_head, t_head = _two_second_clean_opener(40.0)
    cand_start = round(t_head + 2.20, 4)
    cand_pre = [
        {"word": "Nobody", "start": cand_start, "end": round(cand_start + 0.22, 4), "_seg": 0},
        {
            "word": "guessed",
            "start": round(cand_start + 0.27, 4),
            "end": round(cand_start + 0.50, 4),
            "_seg": 0,
        },
    ]
    tail_start = round(cand_start + 0.50 + 2.20, 4)
    cand_post, t_post = make_sentence(
        "box seven held ten thousand dollars on the bonus stage!", tail_start
    )
    rest, end_t = _clean_four_sentences(round(t_post + 0.10, 4))
    c1_words = c1_head + cand_pre + cand_post + rest
    clip1_end = round(end_t + 0.2, 4)
    curve = _make_curve(clip1_end + 5.0, grid_sec=0.1, default_rms=0.1)

    out, _ = _run_stage(
        tmp_path,
        monkeypatch,
        clean_w + c1_words,
        [
            _score_clip(2.0, round(clean_end + 0.2, 4), score=0.9),
            _score_clip(40.0, clip1_end, score=0.8),
        ],
        curve,
        autoclip_opts={"tighten": True, "min_length_s": 10.0},
        run_tag="sec2_stage_both",
    )
    assert "1" in out["rejected"]
    skips = out["rejected"]["1"]["hook"]["reanchor_skips"]
    cand_entries = [e for e in skips if abs(e["start"] - round(cand_start, 3)) < 0.01]
    assert len(cand_entries) == 1
    entry = cand_entries[0]
    assert entry["why"] == "rejected"
    assert "reasons" in entry
    assert "dead_air_first_2s" in entry["reasons"]
    assert "wordless_opening" in entry["reasons"]


# Control for Section 2 (must pass both before and after implementation)


def test_sec2_control_non_rejected_skips_unchanged():
    s0 = _dead_air_prefix(0.0)
    s_conn, t_conn = make_sentence("And nobody guessed box seven in time!", 1.4)
    s_ctx, t_ctx = make_sentence("He opened the final vault for ten thousand dollars!", round(t_conn + 0.1, 4))
    s_shift, _ = make_sentence(STRONG_QUESTION, round(max(t_ctx + 0.1, 5.5), 2))
    res = evaluate_hook(s0 + s_conn + s_ctx + s_shift, 0.0, 26.0, min_length_s=10.0)
    assert res.rejected is True
    skips = res.to_json()["reanchor_skips"]
    assert [e["why"] for e in skips] == ["connective_opener", "needs_context", "shift_too_long"]
    for entry in skips:
        assert set(entry.keys()) == {"start", "why"}
        assert "reasons" not in entry


# ---------------------------------------------------------------------------
# Section 3: Storyline edit record reflects the final outcome
# ---------------------------------------------------------------------------


def _two_moment_storyline_plus_clean_third() -> tuple[list[dict], list[dict], list[dict], dict]:
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.88,
        summary="moment one",
    )
    w2, c2 = _clean_moment(
        60.0,
        lines=(CLEAN_FOURTH, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.82,
        summary="moment two",
    )
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Box seven setup pays off in the vault reveal.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        }
    ]
    curve = _make_curve(c2["end"] + 5.0, grid_sec=0.1, default_rms=0.1)
    return w0 + w1 + w2, [c0, c1, c2], edits, curve


def test_sec3_storyline_dropped_by_plan_updates_storyline_edits(tmp_path, monkeypatch):
    words, clips, edits, curve = _two_moment_storyline_plus_clean_third()
    client = _StorylineRejectClient(
        edits=edits,
        plan_overrides_by_story_order={
            0: {"violates_brief": True, "violation_reason": "off topic"},
        },
    )
    out, out_path = _run_stage_via_queue(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec3_plan_reject",
    )

    assert _storyline_units(out) == []
    story_uid, rej_rec = _rejected_storyline_entry(out)
    assert rej_rec["reasons"]
    first_reason = rej_rec["reasons"][0]
    assert story_uid not in out["units"]

    assert "storyline_edits" in out
    assert len(out["storyline_edits"]) == 1
    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is False
    assert rec["why"] == first_reason

    disk = json.loads(out_path.read_text(encoding="utf-8"))
    disk_data = disk.get("data", disk)
    assert disk_data["storyline_edits"][0]["kept"] is False
    assert disk_data["storyline_edits"][0]["why"] == first_reason


def test_sec3_storyline_dropped_by_plan_sponsor_read_updates_storyline_edits(
    tmp_path, monkeypatch
):
    words, clips, edits, curve = _two_moment_storyline_plus_clean_third()
    client = _StorylineRejectClient(
        edits=edits,
        plan_overrides_by_story_order={
            0: {"sponsor_read": True},
        },
    )
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec3_sponsor_reject",
    )

    assert _storyline_units(out) == []
    _uid, rej_rec = _rejected_storyline_entry(out)
    assert rej_rec["reasons"]
    assert "sponsor_read" in rej_rec["reasons"]

    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is False
    assert rec["why"] == rej_rec["reasons"][0]


def test_sec3_storyline_dropped_by_muted_pass_updates_storyline_edits(tmp_path, monkeypatch):
    words, clips, edits, curve = _two_moment_storyline_plus_clean_third()
    client = _StorylineRejectClient(
        edits=edits,
        muted_reject_story_orders={0},
    )
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        # HS1: muted pass runs when info_card is switched on.
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4, "info_card": True},
        run_tag="sec3_muted_reject",
    )

    assert _storyline_units(out) == []
    _uid, rej_rec = _rejected_storyline_entry(out)
    assert rej_rec["reasons"]

    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is False
    assert rec["why"] == rej_rec["reasons"][0]


def test_sec3_storyline_dropped_by_originality_updates_storyline_edits(tmp_path, monkeypatch):
    # Two storyline edits:
    # - Edit 0 (moments 0, 1): single-layer (no context card -> only "storyline" layer).
    # - Edit 1 (moments 2, 3): two-layer ("storyline" + "card").
    # With two_layer_share=1.0 and two_layer_floor_keep=0, originality keeps Edit 1 and drops
    # Edit 0 with originality_two_layer_share.
    w0, c0 = _clean_moment(2.0, score=0.84, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.80,
        summary="moment one",
    )
    w2, c2 = _clean_moment(
        60.0,
        lines=(CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.94,
        summary="moment two",
    )
    w3, c3 = _clean_moment(
        90.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.90,
        summary="moment three",
    )
    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Single-layer storyline dropped by two-layer share.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "callback",
            "reason": "Two-layer storyline survives originality share check.",
            "segments": [
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
                {"moment": 3, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c3["end"] + 5.0, grid_sec=0.1, default_rms=0.1)
    client = _StorylineRejectClient(
        edits=edits,
        plan_overrides_by_story_order={
            0: {"context_card": "", "card_adds_info": False},
        },
    )
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2 + w3,
        [c0, c1, c2, c3],
        curve,
        client=client,
        autoclip_opts={
            "tighten": True,
            "min_length_s": 8.0,
            "max_clips": 4,
            "two_layer_share": 1.0,
            "two_layer_floor_keep": 0,
            "info_card": True,  # HS1: tests storyline vs storyline+card two-layer share.
        },
        run_tag="sec3_orig_reject",
    )

    assert len(_storyline_units(out)) == 1
    _uid, rej_rec = _rejected_storyline_entry(out)
    assert "originality_two_layer_share" in rej_rec["reasons"]

    records = out["storyline_edits"]
    assert len(records) == 2
    for rec in records:
        _assert_edit_record_shape(rec)
    assert records[0]["kept"] is False
    assert records[0]["why"] == rej_rec["reasons"][0]
    assert records[1]["kept"] is True
    assert records[1]["why"] == ""


def _make_static_then_moving_mp4(path: Path, static_s: float, total_s: float) -> bool:
    """Create a small mp4 that is static black for [0, static_s) and moving noise after."""
    try:
        ff = ffmpeg_bin.ffmpeg()
    except Exception:
        return False
    moving_s = max(2.0, total_s - static_s)
    cmd = [
        ff,
        "-y",
        "-f", "lavfi", "-i", f"color=c=black:s=160x90:r=10:d={static_s:.1f}",
        "-f", "lavfi", "-i", f"nullsrc=s=160x90:r=10:d={moving_s:.1f},geq=random(1)*255:128:128",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map", "[v]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return res.returncode == 0 and path.exists() and path.stat().st_size > 0


def test_sec3_storyline_dropped_by_frame_check_updates_storyline_edits(tmp_path, monkeypatch):
    words, clips, edits, curve = _two_moment_storyline_plus_clean_third()
    total_s = clips[-1]["end"] + 2.0
    video_path = tmp_path / "static_then_moving.mp4"
    if not _make_static_then_moving_mp4(video_path, static_s=55.0, total_s=total_s):
        pytest.skip("ffmpeg unavailable to generate synthetic frame-check video")

    client = _StorylineRejectClient(edits=edits)
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        media_path=video_path,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec3_frame_check",
    )

    assert _storyline_units(out) == []
    _uid, rej_rec = _rejected_storyline_entry(out)
    assert rej_rec["reasons"]
    assert rej_rec["reasons"][0] in {"no_face_or_motion_frame1", "dark_or_silent_window"}

    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is False
    assert rec["why"] == rej_rec["reasons"][0]


def test_sec3_mixed_edits_early_drop_later_drop_and_final_kept(tmp_path, monkeypatch):
    # Edit 0 (moments 0, 1): valid at planner check, later dropped by plan (violates_brief).
    # Edit 1 (moments 2, 3): dropped at planner check (wordless_opening).
    # Edit 2 (moments 4, 5): valid at planner check AND survives to final units.
    w0, c0 = _clean_moment(2.0, score=0.92, summary="moment zero")
    w1, c1 = _clean_moment(
        30.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.88,
        summary="moment one",
    )
    m2_a, t2a = _two_second_clean_opener(60.0)
    m2_b, t2b = make_sentence(CLEAN_FOLLOW, round(t2a + 2.40, 4))
    m2_c, t2c = make_sentence(CLEAN_THIRD, round(t2b + 0.10, 4))
    w2 = m2_a + m2_b + m2_c
    c2 = _score_clip(60.0, round(t2c + 0.20, 4), score=0.84, summary="wordless opener moment")
    w3, c3 = _clean_moment(
        95.0,
        lines=(CLEAN_FOURTH, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.80,
        summary="moment three",
    )
    w4, c4 = _clean_moment(
        130.0,
        lines=(CLEAN_HOOK, CLEAN_FOLLOW, CLEAN_THIRD),
        score=0.90,
        summary="moment four",
    )
    w5, c5 = _clean_moment(
        160.0,
        lines=(SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD),
        score=0.86,
        summary="moment five",
    )

    edits = [
        {
            "relation": "setup_payoff",
            "reason": "Edit zero passes planner then fails brief check.",
            "segments": [
                {"moment": 0, "first_sentence": 0, "last_sentence": 2},
                {"moment": 1, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "contrast",
            "reason": "Edit one fails storyline wordless opening gate.",
            "segments": [
                {"moment": 2, "first_sentence": 0, "last_sentence": 2},
                {"moment": 3, "first_sentence": 0, "last_sentence": 2},
            ],
        },
        {
            "relation": "callback",
            "reason": "Edit two survives every step into final units.",
            "segments": [
                {"moment": 4, "first_sentence": 0, "last_sentence": 2},
                {"moment": 5, "first_sentence": 0, "last_sentence": 2},
            ],
        },
    ]
    curve = _make_curve(c5["end"] + 5.0, grid_sec=0.1, default_rms=0.1)

    # Only edits 0 and 2 reach the planner as storyline units (order 0 and order 1).
    client = _StorylineRejectClient(
        edits=edits,
        plan_overrides_by_story_order={
            0: {"violates_brief": True, "violation_reason": "off brief"},
        },
    )
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2 + w3 + w4 + w5,
        [c0, c1, c2, c3, c4, c5],
        curve,
        client=client,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 6},
        run_tag="sec3_mixed_edits",
    )

    surviving = _storyline_units(out)
    assert len(surviving) == 1
    _uid, rej_rec = _rejected_storyline_entry(out)

    records = out["storyline_edits"]
    assert len(records) == 3
    for rec in records:
        _assert_edit_record_shape(rec)

    assert records[0]["kept"] is False
    assert records[0]["why"] == rej_rec["reasons"][0]

    assert records[1]["kept"] is False
    assert records[1]["why"] == "wordless_opening"

    assert records[2]["kept"] is True
    assert records[2]["why"] == ""


# Control for Section 3 (must pass both before and after implementation)


def test_sec3_control_surviving_storyline_edit_stays_kept_true(tmp_path, monkeypatch):
    words, clips, edits, curve = _two_moment_storyline_plus_clean_third()
    client = _StorylineRejectClient(edits=edits)
    out = _run_stage_with_client(
        tmp_path,
        monkeypatch,
        words,
        clips,
        curve,
        client=client,
        autoclip_opts={"tighten": True, "min_length_s": 8.0, "max_clips": 4},
        run_tag="sec3_ctrl_kept",
    )

    surviving = _storyline_units(out)
    assert len(surviving) == 1
    assert len(out["storyline_edits"]) == 1
    rec = out["storyline_edits"][0]
    _assert_edit_record_shape(rec)
    assert rec["kept"] is True
    assert rec["why"] == ""
