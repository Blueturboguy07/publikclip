"""AutoclipStage: decides which clips to make and how (profile `autoclip` only).

Runs between `score` and `camera`. Input: the scored finalists. Output
(`autoclip.json`): for every finalist index either a `unit` (a clip to render,
one segment or a storyline of several) or a rejection with reasons. Camera and
render read the units, so default jobs (no autoclip stage) are untouched.

Order of work, cheapest first:
  1. hook trim and hook rules on every finalist (SPEC 3a), text only
  2. storyline edits joining 2 or more moments (LLM, SPEC 3c)
  3. one batched LLM plan call: sendability, niche fit, payoff sentence, brief
     violations, sponsor read, context card, optional TTS line
  4. length fit and bucket (SPEC 3b), hook re-check if the start moved
  5. frame-1 face or motion check (SPEC 3a)
  6. originality gate and share (SPEC 3c), loop flag (SPEC 3d)
  7. pre-publish score (SPEC 3e), selection, rotation of caption preset and card style
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from .. import mild_words
from ..asr import word_times
from ..jobs.queue import Stage, StageContext, StageError
from ..music import hooks as music_hooks
from ..music import mode as music_mode
from ..scoring import llm as llm_mod
from ..scoring import rubric
from . import accents, card_facts, cards, finished, frame1, guard, headline as headline_mod, hook as hook_mod, inserts, lengths, loop, originality as orig, photos, probe as probe_mod, retention, rotation, tighten as tighten_mod, variety, voice
from .options import DEFAULT_BUCKETS, AutoclipOptions
from .text import Sentence, flatten_words, plain_text, sentences_of, words_between

EXTENSION_S = 12.0       # how far past a moment's end the payoff may sit
BEFORE_CONTEXT_S = 45.0  # transcript shown to the LLM as "earlier context"
PLAN_BATCH = 4
EARLY_CHANGE_S = 3.0
PROBE_EXTRA_S = 6.0      # source read past a window's end, so a trimmed start can give its seconds back
MUSIC_WINDOW_MAX_S = 30.0  # music_moments never picks a longer window, so buckets above it are not offered
MUTED_OPENING_MAX_S = orig.MUTED_OPENING_MAX_S


def options_fingerprint(settings_autoclip: dict) -> str:
    """Stable hash of the profile options; camera and render use it to notice a changed plan."""
    blob = json.dumps(AutoclipOptions.from_json(settings_autoclip).to_json(), sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def _texts_ok(entry: dict, *keys: str) -> bool:
    """CARD14: a text that is no text makes an answer no answer."""
    return all(isinstance(entry.get(k), (str, type(None))) for k in keys)


def _make_client(llm_mode: str, notify):
    return llm_mod.make_client(llm_mode, notify=notify)


class _Llm:
    """Thin wrapper: counts calls, turns hard stops into StageError, swallows soft failures."""

    def __init__(self, client, emit):
        self.client, self.emit = client, emit
        self.calls = 0
        self.failures = 0

    @property
    def sees_images(self) -> bool:
        return getattr(self.client, "sees_images", True)

    def json(self, prompt: str, schema: dict, images: list[bytes] | None = None):
        self.calls += 1
        try:
            if images:
                return self.client.generate_json(prompt, schema, images=images)
            return self.client.generate_json(prompt, schema)
        except (llm_mod.PublikStopError, llm_mod.QuotaExhaustedError) as err:
            raise StageError(str(err)) from err
        except Exception as err:  # noqa: BLE001 - an optional element is lost, the run goes on
            self.failures += 1
            self.emit(-1, f"autoclip LLM call failed, continuing without it: {err}")
            return None


def _events_in(timeline: list[dict], a: float, b: float) -> list[dict]:
    return [e for e in timeline if e["end"] >= a and e["start"] <= b]


def _before_text(words: list[dict], start: float, seconds: float = BEFORE_CONTEXT_S, max_words: int = 120) -> str:
    prev = [w for w in words if start - seconds <= float(w["start"]) < start]
    return plain_text(prev[-max_words:])


def _story_words(parts: list[list[dict]]) -> list[dict]:
    """Concatenate segment words with a unique `_seg` per part so sentences never span a join."""
    out: list[dict] = []
    for n, part in enumerate(parts):
        for w in part:
            c = dict(w)
            c["_seg"] = ("story", n)
            out.append(c)
    return out


def _speech_rate(words: list[dict], duration: float) -> float:
    return len(words) / duration if duration > 0 else 0.0


def _load_curve(events: dict, job_dir: Path) -> dict | None:
    """The level curve dict (`grid_sec`, `rms`) from `curves.json`, or None if missing or unusable."""
    raw_path = events.get("curves_path")
    path = Path(raw_path) if raw_path else (job_dir / "curves.json")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        rms = [float(x) for x in (data.get("rms") or [])]
        grid = float(data.get("grid_sec") or 0.0)
    except Exception:  # noqa: BLE001
        return None
    if not rms or grid <= 0.0:
        return None
    return {"grid_sec": grid, "rms": rms}


def _make_loudness(events: dict, job_dir: Path, curve: dict | None = None):
    """Build `loudness(a, b) -> float | None` in dBFS from `curves.json`, or None if missing."""
    curve = curve if curve is not None else _load_curve(events, job_dir)
    if curve is None:
        return None
    rms, grid = curve["rms"], curve["grid_sec"]

    def loudness(a: float, b: float) -> float | None:
        if b <= a:
            return None
        # Exclude boundary frames whose 2*grid analysis window overlaps adjacent speech.
        lo = int(math.ceil((a + grid - 1e-9) / grid))
        hi = int(math.floor((b - grid + 1e-9) / grid))
        if lo > hi:
            lo = max(0, int(a / grid))
            hi = max(lo, int(b / grid) - 1)
        if lo >= len(rms) or hi < 0:
            return None
        vals = rms[max(0, lo) : min(len(rms), hi + 1)]
        if not vals:
            return None
        r = math.sqrt(sum(v * v for v in vals) / len(vals))
        return 20.0 * math.log10(r) if r > 1e-9 else -100.0

    return loudness


def _early_change(scene_times: list[float], timeline: list[dict], start: float) -> bool:
    if any(start <= t <= start + EARLY_CHANGE_S for t in scene_times):
        return True
    return any(
        e["type"] != "pause" and e["end"] >= start and e["start"] <= start + EARLY_CHANGE_S for e in timeline
    )


def _keep_reanchor(dst: hook_mod.HookResult, src: hook_mod.HookResult | dict | None) -> hook_mod.HookResult:
    if isinstance(src, hook_mod.HookResult) and src.reanchored:
        dst.reanchored = True
        dst.original_start = src.original_start
        dst.reanchored_s = src.reanchored_s
        dst.reanchor_reason = src.reanchor_reason
    elif isinstance(src, dict) and src.get("reanchored"):
        dst.reanchored = True
        dst.original_start = src.get("original_start")
        dst.reanchored_s = float(src.get("reanchored_s") or 0.0)
        dst.reanchor_reason = str(src.get("reanchor_reason") or "")
    return dst


_QUESTION_TRAIL = "\"'\u201c\u201d\u2018\u2019\u00bb\u203a)]}>"


def _ends_with_question(word: str) -> bool:
    return word.strip().rstrip(_QUESTION_TRAIL).endswith("?")


def _next_unit_start(
    after_end: float,
    kept_units: dict[int, dict],
    exclude_idx: int | None = None,
) -> float | None:
    later = [
        float(u["start"])
        for k, u in kept_units.items()
        if k != exclude_idx and float(u["start"]) >= after_end - 1e-9
    ]
    return min(later) if later else None


def _ext_blocked_by(unit: dict, kept_units: dict[int, dict], idx: int) -> bool:
    orig_end = unit.get("_ext_orig_end")
    if orig_end is None:
        return False
    next_start = _next_unit_start(float(orig_end), kept_units, exclude_idx=idx)
    return next_start is not None and float(unit["end"]) > next_start + 1e-9


def _headline_score(unit: dict) -> tuple:
    """(has a score, odd, pull) of the headline of a clip (HS2): of two clips with the same footage the higher one stays."""
    h = next(iter((unit.get("_headlines") or {}).values()), {})
    return (True, h["odd"], h["pull"]) if "pull" in h else (False, False, 0.0)


def _neighbour_conflict(a: dict, b: dict) -> bool:
    orig_a = a.get("_ext_orig_end")
    if orig_a is not None and float(b["start"]) >= float(orig_a) - 1e-9 and float(a["end"]) > float(b["start"]) + 1e-9:
        return True
    orig_b = b.get("_ext_orig_end")
    if orig_b is not None and float(a["start"]) >= float(orig_b) - 1e-9 and float(b["end"]) > float(a["start"]) + 1e-9:
        return True
    return False


def _wordless_gate_ext(
    start: float,
    end: float,
    tplan: tighten_mod.TightenPlan,
    tplan_for,
    words: list[dict],
    timeline: list[dict],
    min_length_s: float,
    payoff_end: float | None = None,
    max_length_s: float | None = None,
    next_unit_start: float | None = None,
) -> tuple[float, tighten_mod.TightenPlan, float | None, float | None, dict | None, dict | None]:
    """Enforce `MID_WORDLESS_MAX_S` on a planned single unit: shorten before the stretch when
    the shorter window stays at least `min_length_s`, passes the gate, does not end on a
    question, and does not cut off a recorded payoff sentence; when `question_end` or
    `payoff_lost` blocks shortening, try extending to up to `WORDLESS_EXTEND_TRIES` finished
    sentences within `WORDLESS_EXTEND_MAX_S`; else reject."""
    w_len, w_start = tighten_mod.longest_wordless(words_between(words, start, end), tplan, timeline)
    w_len_r = round(float(w_len), 3)
    if w_len_r <= tighten_mod.MID_WORDLESS_MAX_S:
        return end, tplan, None, None, None, None
    cut_end = w_start + tighten_mod.WORD_PAD_S
    short_words = words_between(words, start, cut_end)
    short_tplan = tplan_for(start, cut_end)
    short_w_len, _ = tighten_mod.longest_wordless(short_words, short_tplan, timeline)
    rej: dict = {"end": round(float(end), 3), "wordless_s": w_len_r}
    if (
        short_tplan.duration >= min_length_s - 1e-9
        and round(float(short_w_len), 3) <= tighten_mod.MID_WORDLESS_MAX_S
    ):
        kept = sorted(
            (w for w in short_words if float(w["end"]) <= cut_end + 1e-9),
            key=lambda w: (float(w["end"]), float(w["start"])),
        )
        if kept and _ends_with_question(str(kept[-1].get("word", ""))):
            rej["wordless_cut"] = "question_end"
        elif payoff_end is not None and cut_end < float(payoff_end) - 1e-9:
            rej["wordless_cut"] = "payoff_lost"
        else:
            return cut_end, short_tplan, round(cut_end, 3), None, None, None

    if rej.get("wordless_cut") in ("question_end", "payoff_lost"):
        max_len = 60.0 if max_length_s is None else float(max_length_s)
        all_sents = sentences_of(words)
        cands = [
            idx
            for idx, s in enumerate(all_sents)
            if end + 1e-9 < s.end <= end + tighten_mod.WORDLESS_EXTEND_MAX_S + 1e-9
        ][: tighten_mod.WORDLESS_EXTEND_TRIES]

        def _cand_for(idx: int) -> tuple[float, tighten_mod.TightenPlan]:
            e_long = lengths.end_time_for(all_sents, idx)
            tplan_long = tplan_for(start, e_long)
            short = tplan_long.duration < 20.0
            ce = lengths.end_time_for(all_sents, idx, short=short)
            tp = tplan_for(start, ce) if abs(ce - e_long) > 1e-9 else tplan_long
            return ce, tp

        tried_ends: list[float] = []
        for pos, idx in enumerate(cands):
            cand_end, cand_tplan = _cand_for(idx)
            tried_ends.append(round(float(cand_end), 3))
            if next_unit_start is not None and cand_end > float(next_unit_start) + 1e-9:
                continue
            if cand_tplan.duration > max_len + 1e-9:
                continue
            cand_words = words_between(words, start, cand_end)
            cand_w_len, _ = tighten_mod.longest_wordless(cand_words, cand_tplan, timeline)
            if round(float(cand_w_len), 3) > tighten_mod.MID_WORDLESS_MAX_S:
                continue
            cand_kept = sorted(
                (w for w in cand_words if float(w["end"]) <= cand_end + 1e-9),
                key=lambda w: (float(w["end"]), float(w["start"])),
            )
            if cand_kept and _ends_with_question(str(cand_kept[-1].get("word", ""))):
                continue
            all_ends = list(tried_ends)
            for rest_idx in cands[pos + 1 :]:
                rest_end, _ = _cand_for(rest_idx)
                all_ends.append(round(float(rest_end), 3))
            ext_rej = {**rej, "extend_tried": len(all_ends), "extend_candidates": all_ends}
            return cand_end, cand_tplan, None, round(cand_end, 3), None, ext_rej
        rej["extend_tried"] = len(tried_ends)
        if tried_ends:
            rej["extend_candidates"] = tried_ends

    return end, tplan, None, None, rej, None


def _opening_in_cut(unit: dict) -> bool:
    """Check that later trims kept the planned context and that the hook starts by two seconds."""
    hook = unit.get("spoken_hook")
    context = unit.get("spoken_context")
    if hook is None or not context or len(unit["segments"]) != 1 or unit.get("loop") or unit.get("needs_context"):
        return False
    start, end = hook["source_start_s"], hook["source_end_s"]
    spans = unit.get("keep_ranges") or [(part["start"], part["end"]) for part in unit["segments"]]
    context_start, context_end = context
    if spans[0][0] > context_start + 0.001 or spans[-1][1] < context_end - 0.001:
        return False
    cuts = [(float(ca), float(cb)) for ca, cb in (unit.get("tightening") or {}).get("cuts") or []]
    offset = 0.0
    at: float | None = None
    start_idx = -1
    for idx, (a, b) in enumerate(spans):
        if at is None and a <= start + 0.001 and start <= b + 0.001:
            at = offset + max(0.0, start - a)
            start_idx = idx
        if at is not None and a <= end + 0.001 and end <= b + 0.001:
            for j in range(start_idx, idx):
                gap_a, gap_b = spans[j][1], spans[j + 1][0]
                if not any(abs(ca - gap_a) <= 0.01 and abs(cb - gap_b) <= 0.01 for ca, cb in cuts):
                    return False
            hook["output_start_s"] = round(at, 3)
            return round(at, 3) <= 2.0
        offset += b - a
    return False


def _title_for_plan(opts: AutoclipOptions, ingest: dict) -> str:
    return opts.title or (ingest.get("title") or "")


def _wording(opts: AutoclipOptions) -> str:
    c = headline_mod.campaign_of(opts)
    parts = [orig.campaign_rules(c.products, c.must, c.never)] if c else []
    if opts.hook_must_contain:
        parts.append(f'Every headline must hold this phrase, word for word: "{opts.hook_must_contain}". ')
    return "".join(parts)


def _hook_span(window: cards.Span, duration: float, opts: AutoclipOptions) -> cards.Span:
    """When required_hooks or hook_must_contain is set, keep the headline visible from 0.0 s through at least 3.0 s (HS24)."""
    start, end = float(window[0]), float(window[1])
    if opts.required_hooks or opts.hook_must_contain:
        start = 0.0
        end = max(end, min(float(duration), 3.0))
    return round(start, 2), round(end, 2)


def _turns(words: list[dict]) -> str:
    """The words of a clip, a new line whenever somebody else speaks."""
    lines: list[list[dict]] = []
    for w in words:
        if not lines or lines[-1][-1].get("speaker") != w.get("speaker"):
            lines.append([])
        lines[-1].append(w)
    return "\n".join(plain_text(line) for line in lines)


def _around(words: list[dict], segments: list[dict]) -> tuple[str, str]:
    """What the source says up to 30 s before and after a clip; between the parts of a storyline too, with the part before."""
    s, spans = headline_mod.CONTEXT_S, [(float(g["start"]), float(g["end"])) for g in segments]
    if not words or not spans:
        return "", ""

    def said(a: float, b: float) -> str:
        return _turns([w for w in words_between(words, a, b) if not any(x <= float(w["start"]) < y for x, y in spans)])
    before = [said(a - s, a) for a, _ in spans]
    after = [said(b, b + s) for _, b in spans]
    return "\n[...]\n".join(filter(None, before)), "\n[...]\n".join(filter(None, after))


def _shown(record: dict, archetype: str, start: float, end: float, **more) -> dict:
    """The overlay that draws a headline record."""
    return {"text": record["text"], "archetype": archetype, "start": start, "end": end,
            **({"emoji": list(record["emoji"])} if record.get("emoji") else {}),
            **({"exact": True} if record.get("exact") else {}), **more}


def _two_layers(unit: dict) -> bool:
    """Two layers of ours, a cut-out picture that may still come (HS7) counted as one."""
    return len(unit["layer_types"]) + bool(unit.get("_may_graphic")) >= 2


def _wordless_gate(
    start: float,
    end: float,
    tplan: tighten_mod.TightenPlan,
    tplan_for,
    words: list[dict],
    timeline: list[dict],
    min_length_s: float,
    payoff_end: float | None = None,
    max_length_s: float | None = None,
    next_unit_start: float | None = None,
) -> tuple[float, tighten_mod.TightenPlan, float | None, float | None, dict | None]:
    return _wordless_gate_ext(
        start, end, tplan, tplan_for, words, timeline,
        min_length_s, payoff_end, max_length_s, next_unit_start,
    )[:5]


class AutoclipStage(Stage):
    name = "autoclip"
    schema_version = 4  # 2: no info card (HS1). 3: one headline for the whole clip (HS2). 4: written after the cut, checked

    def artifacts_ok(self, ctx: StageContext, data: dict) -> bool:
        return data.get("options_fingerprint") == options_fingerprint(ctx.settings.autoclip)

    # ------------------------------------------------------------------
    def run(self, ctx: StageContext) -> dict:
        prior = ctx.prior or {}
        ingest, diarize, events = prior.get("ingest"), prior.get("diarize"), prior.get("events")
        score, cands = prior.get("score"), prior.get("candidates")
        if not (ingest and diarize and events and score):
            raise StageError("autoclip needs ingest + diarize + events + score outputs.")
        opts = AutoclipOptions.from_json(ctx.settings.autoclip)
        opts.source_channel = opts.source_channel or str((prior.get("ingest") or {}).get("channel") or "")
        if not opts.hook_first and finished.applies(opts, ingest.get("probe")):
            return self._run_finished(ctx, opts, prior)
        if opts.hook_first and (music_mode.is_music(prior) or music_mode.is_action(prior)):
            raise StageError("No clip passed the profile rules. The campaign requires a spoken hook in the first two seconds.")
        if music_mode.is_music(prior):
            return self._run_music(ctx, opts, ingest, score)
        if music_mode.is_action(prior):
            return self._run_action(ctx, opts, ingest, score)
        if not rotation.pools_ok(opts):
            ctx.emit(-1, "autoclip: fewer than 3 caption presets or card styles in rotation (SPEC 3c wants 3 or more).")

        words = flatten_words(diarize["segments"])
        curve = _load_curve(events, ctx.job_dir) if opts.tighten else None
        if curve is not None:
            words = tighten_mod.clamp_long_words(words, curve)
        timeline = events["timeline"]
        clips = score["clips"]
        scene_path = ctx.job_dir / "scenes.json"
        scene_times = json.loads(scene_path.read_text()) if scene_path.exists() else []
        title = opts.title or (ingest.get("title") or "")
        media = ingest["media_path"]

        try:
            client = _make_client(ctx.settings.llm_mode, lambda msg: ctx.emit(-1, msg))
        except llm_mod.LlmError as err:
            raise StageError(str(err)) from err
        llm = _Llm(client, ctx.emit)

        rejected: dict[str, dict] = {}
        story_edit_entries: dict[int, dict] = {}
        story_first_reject: dict[int, str] = {}

        def reject(i: int, *reasons: str, unit: dict | None = None, **extra) -> None:
            if i in story_edit_entries and i not in story_first_reject and reasons:
                story_first_reject[i] = str(reasons[0])
            rec: dict = {"reasons": list(reasons), "start": clips[i]["start"], "end": clips[i]["end"], **extra}
            if unit is not None:
                ext_orig = unit.get("_ext_orig_end")
                ext_end = unit.get("wordless_extended_end")
                if ext_orig is not None and ext_end is not None and "wordless_mid" not in reasons:
                    ext_end_r = round(float(ext_end), 3)
                    rec["end"] = ext_end_r
                    rec["wordless_extended_end"] = ext_end_r
                    rec["end_before_extension"] = round(float(ext_orig), 3)
                if any(r in ("originality_gate", "originality_two_layer_share") for r in reasons):
                    if opts.info_card:
                        rec["card_reject"] = unit.get("card_reject")
                    rec["vo_reject"] = unit.get("vo_reject")
            rejected[str(i)] = rec

        # 1. hook rules ---------------------------------------------------
        ctx.emit(0.05, "Applying hook rules…")
        loudness = _make_loudness(events, ctx.job_dir, curve) if opts.tighten else None
        hooks: dict[int, hook_mod.HookResult] = {}
        story_hooks: dict[int, hook_mod.HookResult] = {}
        solo_rejected: dict[int, hook_mod.HookResult] = {}
        for i, clip in enumerate(clips):
            h_story = hook_mod.evaluate_hook(
                words,
                clip["start"],
                clip["end"],
                timeline,
                allow_sponsor_read=opts.allow_sponsor_read,
                min_length_s=opts.min_length_s,
            )
            if not h_story.rejected:
                story_hooks[i] = h_story
            h = (
                hook_mod.evaluate_hook(
                    words,
                    clip["start"],
                    clip["end"],
                    timeline,
                    allow_sponsor_read=opts.allow_sponsor_read,
                    min_length_s=opts.min_length_s,
                    tighten=True,
                    loudness=loudness,
                    curve=curve,
                )
                if opts.tighten
                else h_story
            )
            if h.rejected and not opts.hook_first:
                solo_rejected[i] = h
            else:
                hooks[i] = h

        # Sentences per surviving moment: [hook start, end) for storylines, extended for solo plans.
        moment_sents: dict[int, list[Sentence]] = {
            i: sentences_of(words_between(words, h.start, clips[i]["end"]))
            for i, h in story_hooks.items()
        }
        solo_sents: dict[int, list[Sentence]] = {}
        cap = opts.max_length_s
        raw_cap = cap / (1.0 - tighten_mod.MAX_REMOVED_SHARE) if opts.tighten else cap
        for i, h in hooks.items():
            start = float(clips[i]["start"]) if opts.hook_first else h.start
            ext_end = min(clips[i]["end"] + EXTENSION_S, start + raw_cap)
            solo_sents[i] = sentences_of(words_between(words, start, ext_end))

        # 2. storyline edits ---------------------------------------------
        story_units: dict[int, dict] = {}
        consumed: dict[int, int] = {}
        storyline_edits: list[dict] = []
        usable = [i for i in story_hooks if len(moment_sents[i]) >= 2]
        if not opts.hook_first and opts.max_storylines > 0 and len(usable) >= 2:
            ctx.emit(0.15, "Looking for storyline edits…")
            target = "25 to 45"
            prompt = orig.storyline_prompt(
                [(i, moment_sents[i], clips[i].get("summary", "")) for i in usable],
                target, min(cap, 60.0), opts.max_storylines, title, opts.brief_text,
            )
            answer = llm.json(prompt, orig.STORYLINE_SCHEMA)
            usable_sents = {i: moment_sents[i] for i in usable}
            raw_edits = answer.get("edits") if isinstance(answer, dict) else None
            for raw in raw_edits if isinstance(raw_edits, list) else []:
                edit, record, why = orig.validate_storyline_edit(
                    raw,
                    usable_sents,
                    cap,
                    lengths.end_time_for,
                    consumed,
                    max_gap_s=opts.story_max_gap_s,
                )
                if edit is not None and len(story_units) >= opts.max_storylines:
                    edit, why = None, "invalid"
                if edit is not None and opts.tighten and curve is not None:
                    seg0 = edit.segments[0]
                    seg0_words = words_between(words, seg0.start, seg0.end)
                    seg0_plan = tighten_mod.plan_from_keep_ranges([[seg0.start, seg0.end]])
                    if tighten_mod.wordless_opening(seg0_words, seg0_plan, timeline) > tighten_mod.WORDLESS_MAX_S + 1e-9:
                        edit, why = None, "wordless_opening"
                unit = None
                if edit is not None:
                    self._story_unit_why = ""
                    unit = self._story_unit(edit, words, timeline, clips, story_hooks, opts, moment_sents)
                    if unit is None:
                        why = self._story_unit_why or "invalid"
                if unit is None:
                    storyline_edits.append({**record, "kept": False, "why": why or "invalid"})
                    continue
                primary = edit.segments[0].moment
                story_units[primary] = unit
                for seg in edit.segments:
                    consumed[seg.moment] = primary
                entry = {**record, "kept": True, "why": ""}
                storyline_edits.append(entry)
                story_edit_entries[primary] = entry

        for i, h in solo_rejected.items():
            if i not in consumed:
                reject(i, *h.reasons, hook=h.to_json())

        # 3. plan call over every unit ------------------------------------
        solo = [i for i in hooks if i not in consumed]
        solo_shown_pauses: dict[int, dict[str, tuple[float, float]]] = {}
        items: list[dict] = []
        for i in solo:
            if opts.tighten:
                h_start = float(clips[i]["start"]) if opts.hook_first else hooks[i].start
                plan_end = max(
                    clips[i]["end"],
                    solo_sents[i][-1].end if solo_sents[i] else clips[i]["end"],
                )
                preview_pauses = tighten_mod.find_pauses(words, h_start, plan_end)
                preview_plan = tighten_mod.plan_cuts(
                    preview_pauses, h_start, plan_end, events=timeline, loudness=loudness, curve=curve
                )
                shown = [
                    p for p in preview_plan.pauses
                    if not p.kept and (p.start - h_start) >= tighten_mod.OPENING_S - 1e-9
                ]
                solo_shown_pauses[i] = {p.id: (p.start, p.end) for p in shown}
                clip_pauses = tighten_mod.find_pauses(words, h_start, clips[i]["end"])
                clip_plan = tighten_mod.plan_cuts(
                    clip_pauses, h_start, clips[i]["end"], events=timeline, loudness=loudness, curve=curve
                )
                items.append(
                    {
                        "index": i, "kind": "single clip", "duration": clip_plan.duration,
                        "before": _before_text(words, h_start), "sentences": solo_sents[i],
                        "pauses": shown,
                    }
                )
            else:
                items.append(
                    {
                        "index": i, "kind": "single clip", "duration": clips[i]["end"] - hooks[i].start,
                        "before": _before_text(words, hooks[i].start), "sentences": solo_sents[i],
                    }
                )
        for primary, unit in story_units.items():
            items.append(
                {
                    "index": primary, "kind": f"storyline of {len(unit['segments'])} moments", "duration": unit["duration"],
                    "before": "", "sentences": unit["_sentences"],
                }
            )
        if opts.hook_first:
            for item in items:
                item["moment_last_sentence"] = max((line.index for line in item["sentences"]
                                                    if line.start < float(clips[item["index"]]["end"])), default=-1)
        ctx.emit(0.3, "Planning originality elements…")
        plans = self._plan(llm, items, title, opts)
        writer_saw = {it["index"]: " ".join(s.text for s in it["sentences"]) for it in items}

        # 4. build candidate units with length fit ------------------------
        buckets = lengths.assign_buckets(
            len(solo), opts.rotation_offset, opts.bucket_weights, opts.length_bucket, opts.max_length_s
        )
        units: dict[int, dict] = {}
        for n, i in enumerate(solo):
            plan = plans.get(i)
            if plan is None:
                reject(i, "no_llm_plan")
                continue
            if plan.get("violates_brief"):
                reject(i, "violates_brief", detail=str(plan.get("violation_reason", ""))[:200])
                continue
            if plan.get("sponsor_read") and not opts.allow_sponsor_read:
                reject(i, "sponsor_read")
                continue
            unit = self._solo_unit(
                i, clips[i], hooks[i], solo_sents[i], plan, buckets[n], words, timeline, opts,
                loudness=loudness, curve=curve, shown_pauses=solo_shown_pauses.get(i),
            )
            if isinstance(unit, str):
                reject(i, unit)
                continue
            if isinstance(unit, tuple):
                reason, extra = unit
                reject(i, reason, **extra)
                continue
            units[i] = unit
        for primary, unit in story_units.items():
            plan = plans.get(primary)
            if plan is None:
                # No plan answer: its moments are not published this run rather than guessed at.
                for seg in unit["segments"]:
                    reject(seg["moment"], "no_llm_plan")
                continue
            if plan.get("violates_brief") or (plan.get("sponsor_read") and not opts.allow_sponsor_read):
                for seg in unit["segments"]:
                    reject(seg["moment"], "violates_brief" if plan.get("violates_brief") else "sponsor_read")
                continue
            unit["plan"] = plan
            if opts.picture_layout == "full":
                unit["literal_visuals"] = plan.get("literal_visuals")
            unit["length"] = {
                "duration": round(unit["duration"], 2), "bucket": lengths.bucket_of(unit["duration"]),
                "requested_bucket": "storyline", "bucket_met": True,
                "start_vetoes": [],
            }
            units[primary] = unit

        ext_rejected_later: dict[int, tuple[float, float, dict]] = {}

        # 4b. dark or silent opening guard (viral round 1, R1) -------------
        ctx.emit(0.65, "Checking how each clip opens…")
        media_dur = float((ingest.get("probe") or {}).get("duration_sec") or 0.0) or None
        for i in list(units):
            u_pre = units[i]
            orig_pre = u_pre.get("_ext_orig_end")
            end_pre = u_pre.get("end")
            rej_pre = u_pre.get("_ext_reject")
            reason = self._guard_unit(units[i], media, media_dur, opts, words, timeline, loudness=loudness, curve=curve)
            if not reason and opts.hook_first and not _opening_in_cut(u_pre):
                reason = "hook_first_cannot_keep_spoken_hook"
            untrue = word_times.unsure_in(units[i]["segments"], (prior.get("asr") or {}).get("unsure") or [])
            if not reason and untrue:
                reason = ("word_times_unsure", {"word_times": untrue})      # HS18
            if reason:
                if orig_pre is not None and rej_pre is not None:
                    ext_rejected_later[i] = (float(orig_pre), float(end_pre), rej_pre)
                if isinstance(reason, tuple):
                    why, extra = reason
                    reject(i, why, unit=units[i], **extra)
                else:
                    reject(i, reason, unit=units[i])
                units.pop(i)

        # 5. frame-1 check ------------------------------------------------
        ctx.emit(0.7, "Checking first frames…")
        detector = frame1.load_face_detector(lambda f, m: ctx.emit(-1, m)) if units else None
        for i in list(units):
            unit = units[i]
            f1 = frame1.check_frame1(media, unit["segments"][0]["start"], detector)
            unit["frame1"] = f1
            if not f1["ok"]:
                if "_ext_orig_end" in unit and unit.get("_ext_reject") is not None:
                    ext_rejected_later[i] = (float(unit["_ext_orig_end"]), float(unit["end"]), unit["_ext_reject"])
                reject(i, "no_face_or_motion_frame1", unit=unit, frame1=f1)
                units.pop(i)

        # 6. layers: card, VO, hook text, storyline; originality gate ----------
        ctx.emit(0.75, "Building originality layers…")
        vo_ready = bool(not opts.hook_first and opts.vo and voice.available(opts.vo_engine))
        if opts.vo and not opts.hook_first and not vo_ready:
            ctx.emit(-1, f"autoclip: voiceover engine '{opts.vo_engine}' is not available, clips ship without VO.")
        vo_dir = ctx.job_dir / "vo"
        if opts.info_card:
            self._cards_from_cut(llm, units, writer_saw, title, opts)
        for i, unit in units.items():
            self._score(unit, clips[i], words, timeline, scene_times, opts)
        # The headline of a clip costs model calls, so the candidates get theirs best first and only until enough clips are
        # accepted (HS2, "How far down the list"). `waiting`: those that have none yet.
        one_by_one = opts.hook_overlay and (bool(opts.required_hooks) or not opts.info_card)
        waiting = sorted(units, key=lambda i: units[i]["prepublish_score"], reverse=True)
        headline_none_pool: dict[int, dict] = {}

        def build(i: int) -> None:
            waiting.remove(i)
            unit = units[i]
            desk = self._desk(llm, unit, words, title, opts) if (one_by_one and not opts.required_hooks) else None
            picker = self._required_picker(llm, unit, words, title, opts) if (opts.hook_overlay and opts.required_hooks) else None
            reason = self._layers(unit, opts, vo_ready, vo_dir, i, title, desk=desk, pick_required=picker)
            if reason:
                if reason == headline_mod.NONE and opts.headline_optional:
                    headline_none_pool[i] = unit
                if "_ext_orig_end" in unit and unit.get("_ext_reject") is not None:
                    ext_rejected_later[i] = (float(unit["_ext_orig_end"]), float(unit["end"]), unit["_ext_reject"])
                reject(i, reason, unit=unit)
                units.pop(i)
                return
            unit["loop"] = not opts.hook_first and loop.wants_loop(unit["duration"])
            self._trim_plan(unit, opts)

        if not one_by_one:
            for i in sorted(waiting):
                build(i)

        # 7. two-layer share, selection -----------------------------------
        dropped_step8: dict[int, tuple[tuple[str, ...], dict]] = {}
        again = False
        while True:
            if again:
                for u in units.values():
                    for k in (
                        "two_layer_floor", "caption_preset", "card_style", "hook_archetype",
                        "rotation_k", "rank", "hook_overlay", "variety",
                        *(("muted_pass", "muted_note") if opts.info_card else ()), "muted_rewritten", "muted_reject", "headline",
                    ):
                        u.pop(k, None)
                    if u.get("card"):
                        u["card"].pop("style", None)
            again = True
            blocked_ext: set[int] = set()
            while True:
                pool = {i: u for i, u in units.items() if i not in dropped_step8 and i not in blocked_ext and i not in waiting}
                all_ranked = sorted(pool, key=lambda i: pool[i]["prepublish_score"], reverse=True)
                has_two = {i: _two_layers(pool[i]) for i in all_ranked}
                ranked_from_share, dropped_share, floor_used = orig.select_two_layer(
                    all_ranked,
                    has_two,
                    opts.two_layer_share,
                    opts.two_layer_floor_keep,
                )
                # with checked headlines the clips that lose against a better headline go first, and the next candidates fill up
                ranked = list(ranked_from_share) if one_by_one else ranked_from_share[: max(1, opts.max_clips)]
                kept = {i: pool[i] for i in ranked}
                dup_rejects: list[tuple[int, str, int]] = []
                self._drop_duplicates(
                    ranked, kept,
                    lambda idx, why, duplicate_of=None: dup_rejects.append((idx, why, duplicate_of)),
                )
                ranked = ranked[: max(1, opts.max_clips)]
                kept = {i: kept[i] for i in ranked}
                conflicts = [i for i in pool if _ext_blocked_by(pool[i], kept, i)]
                if not conflicts:
                    break
                latest = max(conflicts, key=lambda i: (float(pool[i]["start"]), i))
                blocked_ext.add(latest)
            if one_by_one:  # a clip that lost does not come back
                dropped_step8.update({idx: ((why,), {"duplicate_of": dup_of}) for idx, why, dup_of in dup_rejects})
                dup_rejects = []

            # 8. variety rotation + muted pass ----------------------------
            previous: dict | None = None
            for j, i in enumerate(ranked):
                u = kept[i]
                k = opts.rotation_offset + j
                valid = list((u.get("hook_texts") or {}).keys())
                v = variety.assign(k, opts, ctx.settings.caption_preset, valid, previous)
                u.update(v)
                u["rotation_k"] = k
                u["rank"] = j
                arche = v["hook_archetype"]
                first_seg_dur = (
                    float(u["duration"])
                    if u["kind"] == "single"
                    else (u["segments"][0]["end"] - u["segments"][0]["start"])
                )
                window = cards.hook_window(first_seg_dur) if opts.info_card else (0.0, float(u["duration"]))
                window = _hook_span(window, float(u["duration"]), opts)
                self._show_headline(u, arche if opts.hook_overlay else None, window)
                u["variety"] = {
                    "caption_preset": v["caption_preset"],
                    "card_style": v["card_style"] if u.get("card") else None,
                    "hook_archetype": arche,
                    "vo": bool(u.get("vo")),
                    "music_id": None,        # no music bed yet (see report: stubbed)
                    "music_license": None,
                }
                if u.get("card"):
                    u["card"]["style"] = v["card_style"]
                previous = u["variety"]
            step8_rejects: list[tuple[int, tuple[str, ...], dict]] = []
            if opts.hook_overlay:
                if opts.info_card and not opts.required_hooks:
                    self._muted_pass(llm, kept, words, ranked, opts.reference_hooks, tighten=opts.tighten,
                                     must_contain=opts.hook_must_contain)
                taken = [i for i in ranked if kept[i].pop("_layer_taken", False)]
                for i in list(ranked):
                    if kept[i].get("muted_reject"):
                        why, extra = "muted_pass_failed", {"detail": kept[i]["muted_reject"]}
                    else:  # a clip whose card was just taken off is a clip without a card (CARD2)
                        why, extra = self._gate(kept[i], opts), {}
                    if why:
                        step8_rejects.append((i, (why,), extra))
                        ranked.remove(i)
                        kept.pop(i)
                if taken:  # the two-layer share was counted with those layers
                    now_two = {i: _two_layers(kept[i]) for i in ranked}  # `has_two` also covers dropped clips
                    _, over, floor = orig.select_two_layer(
                        ranked, now_two, opts.two_layer_share, opts.two_layer_floor_keep)
                    for i in over:
                        step8_rejects.append((i, ("originality_two_layer_share",), {}))
                        ranked.remove(i)
                        kept.pop(i)
                    if floor:
                        within, _, _ = orig.select_two_layer(ranked, now_two, opts.two_layer_share, floor_keep=0)
                        for i in ranked:
                            if not now_two[i] and i not in within:
                                kept[i]["two_layer_floor"] = True
            self._drop_duplicates(
                ranked, kept,
                lambda idx, why, duplicate_of=None: step8_rejects.append((idx, (why,), {"duplicate_of": duplicate_of})),
            )
            following = None
            if len(ranked) < max(1, opts.max_clips):
                following = next(iter(waiting), None)
            if following is not None:
                build(following)
            if following is not None or (
                    step8_rejects and any(not _ext_blocked_by(units[b], kept, b) for b in blocked_ext)):
                for idx, reasons, extra in step8_rejects:
                    dropped_step8[idx] = (reasons, extra)
                continue
            break

        for b in sorted(blocked_ext):
            reject(b, "wordless_mid", **units[b]["_ext_reject"])
        for b, (orig_end, ext_end, ext_rej) in ext_rejected_later.items():
            next_s = _next_unit_start(orig_end, kept, exclude_idx=b)
            if next_s is not None and ext_end > next_s + 1e-9:
                reject(b, "wordless_mid", **ext_rej)
        for d in dropped_share:
            reject(d, "originality_two_layer_share", unit=units[d])
        if floor_used:
            share_kept, _, _ = orig.select_two_layer(all_ranked, has_two, opts.two_layer_share, floor_keep=0)
            share_set = set(share_kept)
            floor_units = [i for i in ranked_from_share if not has_two[i] and i not in share_set]
            for i in floor_units:
                units[i]["two_layer_floor"] = True
            ctx.emit(-1, f"autoclip: two-layer floor kept {len(floor_units)} single-layer clip(s).")
        for idx, why, dup_of in dup_rejects:
            reject(idx, why, unit=units[idx], duplicate_of=dup_of)
        for idx, (reasons, extra) in dropped_step8.items():
            reject(idx, *reasons, unit=units[idx], **extra)
        for idx, reasons, extra in step8_rejects:
            reject(idx, *reasons, unit=units[idx], **extra)
        for j, i in enumerate(ranked):
            kept[i]["rank"] = j
        for i in units:
            if i in kept or str(i) in rejected:
                continue
            reject(i, "over_max_clips", unit=units[i])
        for primary, entry in story_edit_entries.items():
            if primary not in kept:
                entry["kept"] = False
                reasons = (rejected.get(str(primary)) or {}).get("reasons") or []
                entry["why"] = story_first_reject.get(primary) or (str(reasons[0]) if reasons else "rejected")

        if not kept and opts.headline_optional and not opts.required_hooks and not opts.hook_must_contain:
            # HS2 app fallback: when no clip is kept, clips refused ONLY for headline_none
            # (never headline_campaign_rules or any other reason) are made without a headline,
            # using the same ranking, duplicate rules, and max_clips cap.
            for idx, (reasons, _extra) in dropped_step8.items():
                if reasons == (headline_mod.NONE,) and idx in units:
                    headline_none_pool[idx] = units[idx]
            for idx, reasons, _extra in step8_rejects:
                if reasons == (headline_mod.NONE,) and idx in units:
                    headline_none_pool[idx] = units[idx]
            fb_candidates = {
                i: u for i, u in headline_none_pool.items()
                if (rejected.get(str(i)) or {}).get("reasons") == [headline_mod.NONE]
            }
            if fb_candidates:
                for u in fb_candidates.values():
                    u["loop"] = not opts.hook_first and loop.wants_loop(u["duration"])
                    self._trim_plan(u, opts)
                    for k in (
                        "two_layer_floor", "caption_preset", "card_style", "hook_archetype",
                        "rotation_k", "rank", "hook_overlay", "variety", "muted_rewritten",
                        "muted_reject", "headline", "needs_graphic",
                    ):
                        u.pop(k, None)
                    if u.get("card"):
                        u["card"].pop("style", None)
                    u["headline_missing"] = True
                    u["hook_overlay"] = None
                    u["hook_archetype"] = None
                fb_blocked_ext: set[int] = set()
                while True:
                    fb_pool = {i: u for i, u in fb_candidates.items() if i not in fb_blocked_ext}
                    fb_ranked = sorted(fb_pool, key=lambda i: fb_pool[i]["prepublish_score"], reverse=True)
                    fb_kept = {i: fb_pool[i] for i in fb_ranked}
                    fb_dup_rejects: list[tuple[int, str, int | None]] = []
                    self._drop_duplicates(
                        fb_ranked, fb_kept,
                        lambda idx, why, duplicate_of=None: fb_dup_rejects.append((idx, why, duplicate_of)),
                    )
                    fb_ranked = fb_ranked[: max(1, opts.max_clips)]
                    fb_kept = {i: fb_kept[i] for i in fb_ranked}
                    conflicts = [i for i in fb_pool if _ext_blocked_by(fb_pool[i], fb_kept, i)]
                    if not conflicts:
                        break
                    latest = max(conflicts, key=lambda i: (float(fb_pool[i]["start"]), i))
                    fb_blocked_ext.add(latest)
                if fb_kept:
                    previous = None
                    for j, i in enumerate(fb_ranked):
                        u = fb_kept[i]
                        k = opts.rotation_offset + j
                        v = variety.assign(k, opts, ctx.settings.caption_preset, [], previous)
                        u.update(v)
                        u["hook_archetype"] = None
                        u["hook_overlay"] = None
                        u["headline_missing"] = True
                        u["rotation_k"] = k
                        u["rank"] = j
                        if u.get("card"):
                            u["card"]["style"] = v["card_style"]
                        u["variety"] = {
                            "caption_preset": v["caption_preset"],
                            "card_style": v["card_style"] if u.get("card") else None,
                            "hook_archetype": None,
                            "vo": u.get("vo") is not None,
                            "music_id": None,
                            "music_license": None,
                        }
                        previous = u["variety"]
                        rejected.pop(str(i), None)
                    for idx in fb_blocked_ext:
                        reject(idx, "wordless_extend_overlap", unit=fb_candidates[idx])
                    for idx, why, dup_of in fb_dup_rejects:
                        reject(idx, why, unit=fb_candidates[idx], duplicate_of=dup_of)
                    for i, u in fb_candidates.items():
                        if i not in fb_kept and i not in fb_blocked_ext and not any(idx == i for idx, _, _ in fb_dup_rejects):
                            reject(i, "over_max_clips", unit=u)
                    ranked = fb_ranked
                    kept = fb_kept
                    for primary, entry in story_edit_entries.items():
                        if primary in kept:
                            entry["kept"] = True
                            entry["why"] = None
                    ctx.emit(-1, f"autoclip: no headline held up; keeping {len(kept)} clip(s) without a headline (headline_optional).")

        if not kept:
            summary = "; ".join(f"clip {k}: {','.join(v['reasons'])}" for k, v in sorted(rejected.items(), key=lambda kv: int(kv[0])))
            raise StageError(f"autoclip: no clip passed the profile rules ({summary or 'no finalists'}).")

        # Only the render knows whether a picture finds a place. A clip that is here because of that picture is refused
        # there when it is not drawn (HS2: a layer counts only if it is in the finished file).
        without, _, _ = orig.select_two_layer(
            ranked, {i: len(kept[i]["layer_types"]) >= 2 for i in ranked}, opts.two_layer_share, opts.two_layer_floor_keep)
        for i in ranked:
            if not kept[i].get("headline_missing") and i not in without and _two_layers(kept[i]) and len(kept[i]["layer_types"]) < 2:
                kept[i]["needs_graphic"] = True

        for idx_k, u in kept.items():
            if isinstance(clips[idx_k].get("research_basis"), dict):
                u["research_basis"] = clips[idx_k]["research_basis"]
            self._finish_evidence(u)
            u.pop("_may_graphic", None)
            u.pop("_words", None)
            u.pop("_kept_pause_spans", None)
            u.pop("_sentences", None)
            u.pop("hook_texts", None)
            u.pop("_headlines", None)
            u.pop("_facts", None)
            u.pop("_ext_orig_end", None)
            u.pop("_ext_reject", None)
        share_two = sum(1 for u in kept.values() if len(u["layer_types"]) >= 2) / len(kept)
        return {
            "profile": "autoclip",
            "options": opts.to_json(),
            "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
            "units": {str(i): u for i, u in kept.items()},
            "order": ranked,
            "rejected": rejected,
            "consumed": {str(m): p for m, p in consumed.items()},
            "storyline_edits": storyline_edits,
            "two_layer_share": round(share_two, 3),
            "originality_share": round(share_two, 3),
            "vo_engine": opts.vo_engine if vo_ready else None,
            "llm_calls": llm.calls,
            "llm_failures": llm.failures,
        }

    # ------------------------------------------------------------------
    def _run_music(self, ctx: StageContext, opts: AutoclipOptions, ingest: dict, score: dict) -> dict:
        """Music footage (no dialogue): the scored music moments become units directly.

        Nothing here reads a transcript, so there is no hook trim, storyline, LLM plan or
        frame-1 face check. Each window is measured on the source first (viral round 1):
          R1  start moved past a dark or silent opening, windows with dark runs dropped
          R8  15 to 25 s preferred, end moved off a fade to black
          R6  the loudest 0.5 s rise, which decides whether a drop line may be used
          R7  flashes and too-fast cuts removed at render time (`cut_plan`)
        The hook line (R5) is held for the whole clip as the headline (R3), next to the track
        card. The originality gate does not apply: the clip is the song itself over the
        footage, which is what music campaigns pay for; render marks it `music_mode`."""
        campaign = headline_mod.campaign_of(opts)
        if campaign and not campaign.filled and opts.hook_overlay and not opts.info_card:
            raise StageError(  # one reason for the whole job, before any clip is made (HS2)
                "autoclip: headline_campaign_rules: this music campaign is paid for, but its wording rules are not filled in. "
                f"Missing in the autoclip options: {', '.join(headline_mod.missing_of(opts))}. No clip was made.")
        title = opts.title or (ingest.get("title") or "")
        label = music_mode.track_label(
            opts.title, opts.brief_text, artist_hint=opts.track_artist, song_hint=opts.track_song,
        )
        artist, song = music_hooks.split_label(label)
        if not artist and opts.track_artist:
            artist = opts.track_artist
        if not song and opts.track_song:
            song = opts.track_song
        exact_names = [x for x in (song, *((f"{song} - {artist}", f"{artist} - {song}") if song and artist else ())) if x]
        media = ingest["media_path"]
        media_dur = float((ingest.get("probe") or {}).get("duration_sec") or 0.0) or None
        ctx.emit(0.3, "Planning clips from the music moments…", mode=music_mode.MODE)
        units: dict[int, dict] = {}
        rejected: dict[str, dict] = {}
        ranked: list[int] = []
        previous: dict | None = None
        used_hooks: set[str] = set()
        headline_none_music: list[dict] = []
        cap = float(opts.max_length_s)
        min_len = min(float(opts.min_length_s), cap)
        clips = score["clips"]
        buckets = lengths.assign_buckets(
            len(clips), opts.rotation_offset, opts.bucket_weights, opts.length_bucket, min(cap, MUSIC_WINDOW_MAX_S)
        )
        has_text = bool(opts.hook_overlay or (label and opts.info_card))
        for i, clip in enumerate(clips):
            if len(ranked) >= max(1, opts.max_clips):
                rejected[str(i)] = {"reasons": ["over_max_clips"], "start": clip["start"], "end": clip["end"]}
                continue
            start, end = float(clip["start"]), float(clip["end"])
            end = min(end, start + cap)
            if end - start < min_len:
                rejected[str(i)] = {"reasons": ["too_short"], "start": start, "end": end}
                continue
            bucket = buckets[i]
            lo, hi = DEFAULT_BUCKETS.get(bucket, (min_len, cap))
            read_end = min(end + PROBE_EXTRA_S, media_dur) if media_dur else end + PROBE_EXTRA_S
            try:
                probe = probe_mod.Probe.load(media, start, read_end)
            except Exception as err:  # noqa: BLE001 - measuring is an extra: a failure leaves the window as it is
                ctx.emit(-1, f"autoclip: could not measure clip {i} ({err}), keeping its window as is.")
                probe = None
            res = guard.guard_window(
                probe, start, end, min_len=min_len, max_len=cap, media_end=media_dur,
                text_spans=[(start - 1.0, read_end + 1.0)] if has_text else [],
                check_end=True, end_cap=hi if bucket == "15-25" else None, end_floor=max(lo, min_len),
            )
            if not res.ok:
                rejected[str(i)] = {"reasons": [res.reject], "start": start, "end": end}
                continue
            start, end = res.start, res.end
            duration = round(end - start, 3)
            base = probe.start if probe else start
            steps = probe.steps(start - base, end - base) if probe else None
            step_db = max(steps) if steps else None
            cut_plan = probe.cut_plan(start - base, end - base) if probe else None
            texts = (
                music_hooks.pick(
                    artist, song, step_db, steps[0] if steps else None, steps[1] if steps else None,
                    used_hooks, list(opts.hook_archetypes or []),
                    positive_only=opts.positive_only,
                    must_contain=opts.hook_must_contain,
                    seed=__import__("zlib").crc32(Path(str(media)).name.encode("utf-8")),
                )
                if opts.hook_overlay else {}
            )
            records, why = self._ready_made(texts, opts, title, (artist, song))
            if why:
                rejected[str(i)] = {"reasons": [why], "start": start, "end": end}
                if why == headline_mod.NONE and opts.headline_optional:
                    headline_none_music.append({
                        "i": i, "clip": clip, "start": start, "end": end, "duration": duration,
                        "bucket": bucket, "lo": lo, "hi": hi, "res": res, "step_db": step_db,
                        "cut_plan": cut_plan,
                    })
                continue
            j = len(ranked)
            k = opts.rotation_offset + j
            v = variety.assign(k, opts, ctx.settings.caption_preset, list(records), previous)
            arche = v["hook_archetype"]
            # The headline is the hook held for the whole clip (R3): fully visible from frame 0.
            # On music videos, show the opening hook immediately from 0.0 s for first-second impact
            # (3.6 s on clips >= 10 s so animated lyric captions and beat-timed text carry the rest cleanly).
            hook_end_s = min(duration, 3.6) if (opts.music_video and duration >= 10.0) else duration
            hook_overlay = (
                _shown(records[arche], arche, cards.HOOK_START_S, hook_end_s, held=not opts.music_video)
                if arche and opts.hook_overlay and arche in records
                else None
            )
            music_score = float(clip.get("score") or 0.0)
            # A persistent "Artist \u00b7 Song" label: the information layer a music clip can carry
            # (the headline adds none). Only when the names were found for sure.
            # With the info card off there is no label: the names may stand in the headline (HS1).
            boxed = label if (opts.info_card and not opts.music_video) else ""
            track_card = {"text": label, "start": 0.0, "end": duration} if boxed else None
            track_layers = (
                [{"type": "card", "start_s": 0.0, "end_s": duration, "text": label, "adds_info": True, "role": "track_card"}]
                if boxed else []
            )
            track_types = ["card"] if boxed else [orig.HOOK] if hook_overlay and not opts.info_card else []
            unit = {
                "index": i,
                "kind": "single",
                "mode": music_mode.MODE,
                "segments": [{"moment": i, "start": round(start, 3), "end": round(end, 3)}],
                "start": round(start, 3),
                "end": round(end, 3),
                "duration": duration,
                "hook": None,
                "needs_context": False,
                "length": {
                    "duration": duration, "bucket": lengths.bucket_of(duration),
                    "requested_bucket": bucket, "bucket_met": lo <= duration <= hi,
                },
                "payoff_end": None,
                "ends_within_2s_of_payoff": False,
                "storyline": None,
                "plan": {},
                "frame1": None,
                "card": None,
                "card_reject": None,
                "vo": None,
                "layers": track_layers,
                "layer_types": track_types,
                "originality_planned": list(track_types),
                "track_card": track_card,
                "loop": False,
                "caption_preset": v["caption_preset"],
                "card_style": v["card_style"],
                "hook_archetype": arche if hook_overlay else None,
                "hook_overlay": hook_overlay,
                **self._headline_record(records.get(arche) if hook_overlay else None, opts),
                "muted_pass": None,
                "muted_note": "music mode: no captions to judge",
                "rotation_k": k,
                "rank": j,
                "variety": {
                    "caption_preset": v["caption_preset"], "card_style": None,
                    "hook_archetype": arche if hook_overlay else None,
                    "vo": False, "music_id": None, "music_license": None,
                },
                "start_guard": res.start_guard(),
                "end_guard": {"trimmed_s": round(res.end_trimmed_s, 3), "reason": res.end_reason},
                "energy_step_db": step_db,
                "cut_plan": cut_plan,
                "track_artist": artist,
                "track_song": song,
                "keep_exact_extra": exact_names,
                "prepublish_score": round(music_score * 100.0, 1),
                **({"research_basis": clips[i]["research_basis"]} if isinstance(clips[i].get("research_basis"), dict) else {}),
                "score_parts": {
                    "music_energy": {"value": round(music_score, 3), "weight": 100.0, "points": round(music_score * 100.0, 2)}
                },
                "base_score": clip.get("score"),
                "best_platform": clip.get("best_platform"),
            }
            dup = guard.duplicate_of(unit, [units[x] for x in ranked])
            if dup:
                rejected[str(i)] = {"reasons": [dup[1]], "duplicate_of": dup[0], "start": start, "end": end}
                continue
            # Plan beat-locked, bright, face-safe visual edit (TS10-TS13) for music videos
            if opts.music_video or opts.beat_cut:
                try:
                    from ..music import beat_edit as beat_edit_mod
                    asr_beats = list(((ctx.prior or {}).get("asr") or {}).get("beats") or [])
                    probe_meta = ingest.get("probe") or {}
                    sw = int(probe_meta.get("width") or 1920)
                    sh = int(probe_meta.get("height") or 1080)
                    bplan = beat_edit_mod.plan_beat_visual_edit(
                        media, start, end, asr_beats, src_w=sw, src_h=sh,
                    )
                    if bplan.get("enabled"):
                        unit["music_beat_plan"] = bplan
                        unit["beats_rel"] = bplan.get("beats_rel") or []
                except Exception as err:  # noqa: BLE001 - never drop a music clip if visual planner hits an edge
                    ctx.emit(-1, f"autoclip: beat visual planner skipped on clip {i} ({err}).")
            if hook_overlay:
                used_hooks.add(music_hooks.norm(hook_overlay["text"]))
            self._finish_evidence(unit)
            units[i] = unit
            ranked.append(i)
            previous = unit["variety"]
        if not units and opts.headline_optional and headline_none_music:
            for item in headline_none_music:
                i = item["i"]
                if len(ranked) >= max(1, opts.max_clips):
                    rejected[str(i)] = {"reasons": ["over_max_clips"], "start": item["start"], "end": item["end"]}
                    continue
                clip, start, end, duration = item["clip"], item["start"], item["end"], item["duration"]
                bucket, lo, hi, res = item["bucket"], item["lo"], item["hi"], item["res"]
                j = len(ranked)
                k = opts.rotation_offset + j
                v = variety.assign(k, opts, ctx.settings.caption_preset, [], previous)
                music_score = float(clip.get("score") or 0.0)
                boxed = label if opts.info_card else ""
                track_card = {"text": label, "start": 0.0, "end": duration} if boxed else None
                track_layers = (
                    [{"type": "card", "start_s": 0.0, "end_s": duration, "text": label, "adds_info": True, "role": "track_card"}]
                    if boxed else []
                )
                track_types = ["card"] if boxed else []
                unit = {
                    "index": i, "kind": "single", "mode": music_mode.MODE,
                    "segments": [{"moment": i, "start": round(start, 3), "end": round(end, 3)}],
                    "start": round(start, 3), "end": round(end, 3), "duration": duration,
                    "hook": None, "needs_context": False,
                    "length": {"duration": duration, "bucket": lengths.bucket_of(duration),
                               "requested_bucket": bucket, "bucket_met": lo <= duration <= hi},
                    "payoff_end": None, "ends_within_2s_of_payoff": False, "storyline": None,
                    "plan": {}, "frame1": None, "card": None, "card_reject": None, "vo": None,
                    "layers": track_layers, "layer_types": track_types, "originality_planned": list(track_types),
                    "track_card": track_card, "loop": False, "caption_preset": v["caption_preset"],
                    "card_style": v["card_style"], "hook_archetype": None, "hook_overlay": None,
                    "headline_missing": True,
                    "muted_pass": None, "muted_note": "music mode: no captions or headline",
                    "rotation_k": k, "rank": j,
                    "variety": {"caption_preset": v["caption_preset"], "card_style": None,
                                "hook_archetype": None, "vo": False, "music_id": None, "music_license": None},
                    "start_guard": res.start_guard(),
                    "end_guard": {"trimmed_s": round(res.end_trimmed_s, 3), "reason": res.end_reason},
                    "energy_step_db": item["step_db"], "cut_plan": item["cut_plan"],
                    "prepublish_score": round(music_score * 100.0, 1),
                    **({"research_basis": clip["research_basis"]} if isinstance(clip.get("research_basis"), dict) else {}),
                    "score_parts": {"music_energy": {"value": round(music_score, 3), "weight": 100.0, "points": round(music_score * 100.0, 2)}},
                    "base_score": clip.get("score"), "best_platform": clip.get("best_platform"),
                    "keep_exact_extra": exact_names,
                    "music_video": bool(opts.music_video),
                    "beats_snapped": bool(opts.beat_cut),
                }
                dup = guard.duplicate_of(unit, [units[x] for x in ranked])
                if dup:
                    rejected[str(i)] = {"reasons": [dup[1]], "duplicate_of": dup[0], "start": start, "end": end}
                    continue
                self._finish_evidence(unit)
                rejected.pop(str(i), None)
                units[i] = unit
                ranked.append(i)
                previous = unit["variety"]
        if not units:
            summary = "; ".join(f"clip {k}: {','.join(v['reasons'])}" for k, v in sorted(rejected.items(), key=lambda kv: int(kv[0])))
            raise StageError(f"autoclip: no music clip passed the profile rules ({summary or 'no finalists'}).")
        return {
            "profile": "autoclip",
            "mode": music_mode.MODE,
            "options": opts.to_json(),
            "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
            "units": {str(i): u for i, u in units.items()},
            "order": ranked,
            "rejected": rejected,
            "consumed": {},
            "storyline_edits": [],
            "two_layer_share": 0.0,
            "originality_share": 0.0,
            "vo_engine": None,
            "llm_calls": 0,
            "llm_failures": 0,
        }

    # ------------------------------------------------------------------
    def _run_action(self, ctx: StageContext, opts: AutoclipOptions, ingest: dict, score: dict) -> dict:
        """Action/gameplay footage (sparse or no speech, `no_speech_fallback == "action"`):
        cuts peak-energy moments using the same window selection as `music_moments` WITHOUT
        marking `mode = "music"` or burning fake music headlines ("WAIT UNTIL THE BASS HITS",
        etc.) or a fake `Artist · Song` `track_card`. Renders clean 1080x1920 action footage
        with optional gaming hook ONLY when brief/title supplies a real gaming context."""
        media = ingest["media_path"]
        media_dur = float((ingest.get("probe") or {}).get("duration_sec") or 0.0) or None
        ctx.emit(0.3, "Planning clips from peak action moments…", mode=music_mode.ACTION_MODE)
        units: dict[int, dict] = {}
        rejected: dict[str, dict] = {}
        ranked: list[int] = []
        previous: dict | None = None
        scores: dict[int, tuple] = {}        # of the headlines of the accepted clips
        headline_none_action: list[dict] = []
        used_hooks: set[str] = set()
        cap = float(opts.max_length_s)
        min_len = min(float(opts.min_length_s), cap)
        clips = score["clips"]
        buckets = lengths.assign_buckets(
            len(clips), opts.rotation_offset, opts.bucket_weights, opts.length_bucket, min(cap, MUSIC_WINDOW_MAX_S)
        )
        llm = None
        must = bool(opts.action_text_from_frames)
        if must or (opts.action_text_from_frames is None and opts.hook_overlay):
            try:
                llm = _Llm(_make_client(ctx.settings.llm_mode, lambda msg: ctx.emit(-1, msg)), ctx.emit)
            except llm_mod.LlmError as err:
                if must:
                    raise StageError(str(err)) from err
                ctx.emit(-1, f"autoclip: no model to look at the frames ({err}), the ready-made hooks are used.")
        for i, clip in enumerate(clips):
            if len(ranked) >= max(1, opts.max_clips):
                rejected[str(i)] = {"reasons": ["over_max_clips"], "start": clip["start"], "end": clip["end"]}
                continue
            start, end = float(clip["start"]), float(clip["end"])
            end = min(end, start + cap)
            if end - start < min_len:
                rejected[str(i)] = {"reasons": ["too_short"], "start": start, "end": end}
                continue
            bucket = buckets[i]
            lo, hi = DEFAULT_BUCKETS.get(bucket, (min_len, cap))
            read_end = min(end + PROBE_EXTRA_S, media_dur) if media_dur else end + PROBE_EXTRA_S
            try:
                probe = probe_mod.Probe.load(media, start, read_end)
            except Exception as err:  # noqa: BLE001
                ctx.emit(-1, f"autoclip: could not measure action clip {i} ({err}), keeping its window as is.")
                probe = None
            res = guard.guard_window(
                probe, start, end, min_len=min_len, max_len=cap, media_end=media_dur,
                text_spans=[],
                check_end=True, end_cap=hi if bucket == "15-25" else None, end_floor=max(lo, min_len),
            )
            if not res.ok:
                rejected[str(i)] = {"reasons": [res.reject], "start": start, "end": end}
                continue
            start, end = res.start, res.end
            duration = round(end - start, 3)
            base = probe.start if probe else start
            steps = probe.steps(start - base, end - base) if probe else None
            step_db = max(steps) if steps else None

            written: dict = {}
            unseen = "" if llm is not None else "no model call"
            span = {"index": i, "segments": [{"moment": i, "start": start, "end": end}]}
            same = [x for x in ranked if guard.shared_s(span, units[x]) > guard.SHARED_MAX_S + 1e-6]
            scored = llm is not None and opts.hook_overlay and not opts.info_card
            if same and not scored:
                rejected[str(i)] = {"reasons": ["duplicate_moment"], "duplicate_of": same[0], "start": start, "end": end}
                continue
            if llm is not None:
                written, why = self._action_text(llm, media, i, start, end, opts, ingest, ctx.job_dir / "vo")
                if why and (must or why in ("violates_brief", headline_mod.NONE, headline_mod.CAMPAIGN)):
                    rejected[str(i)] = {"reasons": [why], "start": start, "end": end}
                    if why == headline_mod.NONE and opts.headline_optional:
                        headline_none_action.append({
                            "i": i, "clip": clip, "start": start, "end": end, "duration": duration,
                            "bucket": bucket, "lo": lo, "hi": hi, "res": res, "step_db": step_db,
                        })
                    continue
                if why:
                    written, unseen = {}, why
            score_now = _headline_score(written)
            better = next((x for x in same if score_now <= scores[x]), None)
            if better is not None:
                rejected[str(i)] = {"reasons": ["duplicate_moment"], "duplicate_of": better, "start": start, "end": end}
                continue
            others = [x for x in ranked if x not in same]      # `same` goes when this clip is accepted
            if same:
                previous = units[others[-1]]["variety"] if others else None
            if written:
                records = {}
                if opts.hook_overlay:  # with the old info card there are texts only (HS1)
                    records = ({a: {"text": t} for a, t in written["hook_texts"].items()} if opts.info_card
                               else written["_headlines"])
            else:
                texts = (
                    music_mode.action_hook_variants(
                        opts.title, opts.brief_text, used_hooks, list(opts.hook_archetypes or []),
                    )
                    if opts.hook_overlay
                    else {}
                )
                records, why = self._ready_made(texts, opts, _title_for_plan(opts, ingest))
                if why:
                    rejected[str(i)] = {"reasons": [why], "start": start, "end": end, "no_frames_text": unseen}
                    if why == headline_mod.NONE and opts.headline_optional:
                        headline_none_action.append({
                            "i": i, "clip": clip, "start": start, "end": end, "duration": duration,
                            "bucket": bucket, "lo": lo, "hi": hi, "res": res, "step_db": step_db,
                        })
                    continue
            j = len(others)
            k = opts.rotation_offset + j
            v = variety.assign(k, opts, ctx.settings.caption_preset, list(records), previous)
            arche = v["hook_archetype"]
            h_start, h_end = cards.card_window(duration) if opts.info_card else (0.0, duration)
            hook_overlay = (
                _shown(records[arche], arche, round(h_start, 2), round(h_end, 3), held=False)
                if arche and opts.hook_overlay and arche in records and not frame1.contains_meta_leak(records[arche]["text"])
                else None
            )
            action_score = float(clip.get("score") or 0.0)
            types = [] if opts.info_card else (
                ([orig.HOOK] if hook_overlay else []) + ([orig.SFX] if opts.sfx and hook_overlay and retention.sfx_ready("hook") else []))
            unit = {
                "index": i,
                "kind": "single",
                "mode": music_mode.ACTION_MODE,
                "segments": [{"moment": i, "start": round(start, 3), "end": round(end, 3)}],
                "start": round(start, 3),
                "end": round(end, 3),
                "duration": duration,
                "hook": None,
                "needs_context": False,
                "length": {
                    "duration": duration, "bucket": lengths.bucket_of(duration),
                    "requested_bucket": bucket, "bucket_met": lo <= duration <= hi,
                },
                "payoff_end": None,
                "ends_within_2s_of_payoff": False,
                "storyline": None,
                "plan": {},
                "frame1": None,
                "card": None,
                "card_reject": None,
                "vo": None,
                "layers": [],
                "layer_types": types,
                "originality_planned": list(types),
                "track_card": None,
                "loop": False,
                "caption_preset": v["caption_preset"],
                "card_style": None,
                "hook_archetype": arche if hook_overlay else None,
                "hook_overlay": hook_overlay,
                **self._headline_record(records.get(arche) if hook_overlay else None, opts),
                "muted_pass": True,
                "muted_note": "action mode: visual gameplay moment",
                "rotation_k": k,
                "rank": j,
                "variety": {
                    "caption_preset": v["caption_preset"], "card_style": None,
                    "hook_archetype": arche if hook_overlay else None,
                    "vo": False, "music_id": None, "music_license": None,
                },
                "start_guard": res.start_guard(),
                "end_guard": {"trimmed_s": round(res.end_trimmed_s, 3), "reason": res.end_reason},
                "energy_step_db": step_db,
                "cut_plan": None,
                "prepublish_score": round(action_score * 100.0, 1),
                **({"research_basis": clips[i]["research_basis"]} if isinstance(clips[i].get("research_basis"), dict) else {}),
                "score_parts": {
                    "action_energy": {"value": round(action_score, 3), "weight": 100.0, "points": round(action_score * 100.0, 2)}
                },
                "base_score": clip.get("score"),
                "best_platform": clip.get("best_platform"),
            }
            if hook_overlay:
                unit["hook_from"] = "frames" if written else f"ready-made ({unseen})"
            if written:
                unit.update({k: written[k] for k in (
                    "plan", "card", "card_reject", "headline_checked", "headline_person", "layers", "layer_types", "originality_planned")
                    if k in written})
                unit["text_from_frames"] = True
                (_, h1), _card = finished.windows(duration)
                if unit["hook_overlay"]:
                    unit["hook_overlay"].update(start=0.0, end=h1 if opts.info_card else duration)
                if unit["card"]:  # its times were set in _layers
                    style = finished.card_style(v["card_style"], unit["card"]["text"], opts.card_styles)
                    unit["card_style"] = unit["variety"]["card_style"] = style
                    unit["card"]["style"] = style
            dup = guard.duplicate_of(unit, [units[x] for x in others])
            if dup:
                rejected[str(i)] = {"reasons": [dup[1]], "duplicate_of": dup[0], "start": start, "end": end}
                continue
            if hook_overlay:
                used_hooks.add(music_hooks.norm(hook_overlay["text"]))
            for x in same:
                gone = units.pop(x)
                ranked.remove(x)
                rejected[str(x)] = {"reasons": ["duplicate_moment"], "duplicate_of": i, "start": gone["start"], "end": gone["end"]}
            self._finish_evidence(unit)
            scores[i] = score_now
            units[i] = unit
            ranked.append(i)
            previous = unit["variety"]
        if not units and opts.headline_optional and headline_none_action:
            for item in headline_none_action:
                i = item["i"]
                if len(ranked) >= max(1, opts.max_clips):
                    rejected[str(i)] = {"reasons": ["over_max_clips"], "start": item["start"], "end": item["end"]}
                    continue
                clip, start, end, duration = item["clip"], item["start"], item["end"], item["duration"]
                bucket, lo, hi, res = item["bucket"], item["lo"], item["hi"], item["res"]
                j = len(ranked)
                k = opts.rotation_offset + j
                v = variety.assign(k, opts, ctx.settings.caption_preset, [], previous)
                action_score = float(clip.get("score") or 0.0)
                unit = {
                    "index": i, "kind": "single", "mode": music_mode.ACTION_MODE,
                    "segments": [{"moment": i, "start": round(start, 3), "end": round(end, 3)}],
                    "start": round(start, 3), "end": round(end, 3), "duration": duration,
                    "hook": None, "needs_context": False,
                    "length": {"duration": duration, "bucket": lengths.bucket_of(duration),
                               "requested_bucket": bucket, "bucket_met": lo <= duration <= hi},
                    "payoff_end": None, "ends_within_2s_of_payoff": False, "storyline": None,
                    "plan": {}, "frame1": None, "card": None, "card_reject": None, "vo": None,
                    "layers": [], "layer_types": [], "originality_planned": [],
                    "track_card": None, "loop": False, "caption_preset": v["caption_preset"],
                    "card_style": None, "hook_archetype": None, "hook_overlay": None,
                    "headline_missing": True,
                    "muted_pass": True, "muted_note": "action mode: visual gameplay moment",
                    "rotation_k": k, "rank": j,
                    "variety": {"caption_preset": v["caption_preset"], "card_style": None,
                                "hook_archetype": None, "vo": False, "music_id": None, "music_license": None},
                    "start_guard": res.start_guard(),
                    "end_guard": {"trimmed_s": round(res.end_trimmed_s, 3), "reason": res.end_reason},
                    "energy_step_db": item["step_db"], "cut_plan": None,
                    "prepublish_score": round(action_score * 100.0, 1),
                    **({"research_basis": clip["research_basis"]} if isinstance(clip.get("research_basis"), dict) else {}),
                    "score_parts": {"action_energy": {"value": round(action_score, 3), "weight": 100.0, "points": round(action_score * 100.0, 2)}},
                    "base_score": clip.get("score"), "best_platform": clip.get("best_platform"),
                }
                dup = guard.duplicate_of(unit, [units[x] for x in ranked])
                if dup:
                    rejected[str(i)] = {"reasons": [dup[1]], "duplicate_of": dup[0], "start": start, "end": end}
                    continue
                self._finish_evidence(unit)
                rejected.pop(str(i), None)
                units[i] = unit
                ranked.append(i)
                previous = unit["variety"]
        if not units:
            summary = "; ".join(f"clip {k}: {','.join(v['reasons'])}" for k, v in sorted(rejected.items(), key=lambda kv: int(kv[0])))
            raise StageError(f"autoclip: no action clip passed the profile rules ({summary or 'no finalists'}).")
        return {
            "profile": "autoclip",
            "mode": music_mode.ACTION_MODE,
            "options": opts.to_json(),
            "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
            "units": {str(i): u for i, u in units.items()},
            "order": ranked,
            "rejected": rejected,
            "consumed": {},
            "storyline_edits": [],
            "two_layer_share": 0.0,
            "originality_share": 0.0,
            "vo_engine": None,
            "llm_calls": llm.calls if llm else 0,
            "llm_failures": llm.failures if llm else 0,
        }

    def _action_text(self, llm: _Llm, media: str, i: int, start: float, end: float, opts: AutoclipOptions, ingest: dict,
                     vo_dir: Path) -> tuple[dict, str]:
        """(unit parts, refusal) for one wordless clip: hook texts and card written from its own frames."""
        duration = round(end - start, 3)
        title = f"{opts.title or ingest.get('title') or ''} (footage: {finished.footage_name(media)})"
        item = {"index": i, "kind": "single", "duration": duration, "before": "", "sentences": []}
        prompt = orig.plan_prompt([item], title, opts.brief_text, opts.niche, False, opts.reference_hooks,
                                  info_card=opts.info_card, wording=_wording(opts), frames=True, channel=opts.source_channel)
        shots = finished.jpegs(finished.sample_frames(media, start, end, count=8))
        plan = llm.json(prompt + finished.note(True, opts.info_card), orig.plan_schema(opts.info_card, single=True, frames=True), images=shots) if shots else None
        if not isinstance(plan, dict) or not all(k in plan for k in orig.plan_required(opts.info_card, frames=True)):
            return {}, "no_text_from_frames"
        if plan.get("violates_brief"):
            return {}, "violates_brief"
        part = {"kind": "single", "segments": [{"moment": i, "start": start, "end": end}], "duration": duration,
                "storyline": None, "needs_context": False, "plan": plan, "_words": []}
        picker = self._required_picker(llm, part, [], title, opts, shots) if opts.required_hooks else None
        desk = None if opts.required_hooks else self._desk(llm, part, [], title, opts, shots, media)
        return part, self._layers(part, opts, False, vo_dir, i, title, finished.windows(duration),
                                  seen=llm.sees_images, desk=desk, pick_required=picker)

    @staticmethod
    def _required_picker(llm: _Llm, unit: dict, words: list[dict], title: str, opts: AutoclipOptions,
                         shots: list[bytes] | None = None):
        """Model call that picks one true verbatim line from `opts.required_hooks` with the clip transcript in view (HS24)."""
        said = _turns(unit.get("_words", []))
        before, after = _around(words, unit["segments"])
        prompt = headline_mod.pick_required_prompt(
            opts.required_hooks,
            said=said,
            before=before,
            after=after,
            title=title,
            brief=opts.brief_text,
            frames=len(shots or ()),
            channel=opts.source_channel,
        )
        schema = headline_mod.pick_required_schema(len(opts.required_hooks))

        def pick():
            return llm.json(prompt, schema, images=shots or None)

        return pick

    @staticmethod
    def _desk(llm: _Llm, unit: dict, words: list[dict], title: str, opts: AutoclipOptions, shots: list[bytes] | None = None,
              media: str = ""):
        """(write, check) for the headline of one finished cut (HS2). `words`: those of the whole source. With `shots` the clip
        is written from its frames: the plan call has already written the first lines."""
        said = _turns(unit.get("_words", []))
        before, after = _around(words, unit["segments"])
        plain = plain_text(unit.get("_words", []))
        sentences = [plain_text(s.words) for s in sentences_of(unit.get("_words", []))]
        facts = headline_mod.Facts(said=plain, title=f"{opts.title}\n{title}", brief=opts.brief_text, seen=bool(shots),
                                   campaign=headline_mod.campaign_of(opts), channel=opts.source_channel,
                                   must_contain=opts.hook_must_contain)
        first = [(unit.get("plan") or {}).get("hook_variants") if shots else None]

        def write(refused: list[dict]):
            ready = first.pop() if first else None
            if ready is not None:
                return ready
            prompt = orig.write_prompt(
                said=said or "(no speech)", before=before, after=after, title=title, brief=opts.brief_text, niche=opts.niche,
                wording=_wording(opts), reference_hooks=opts.reference_hooks, refused=refused, channel=opts.source_channel)
            return llm.json(prompt + (finished.WRITE_NOTE if shots else ""), orig.WRITE_SCHEMA, images=shots or None)

        look: list[bytes] | None = None

        def check(texts: list[str]):
            nonlocal look
            if shots and look is None:
                a, b = unit["segments"][0]["start"], unit["segments"][0]["end"]
                look = finished.jpegs(finished.sample_frames(media, a, b, count=headline_mod.CHECK_FRAMES))
            things = [] if shots or not opts.graphics else photos.names()
            n = len(look or [])
            answer = llm.json(headline_mod.check_prompt(texts, said=said, before=before, after=after, title=title,
                                                        brief=opts.brief_text, frames=n, things=things, channel=opts.source_channel,
                                                        products=facts.campaign.products if facts.campaign else ()),
                              headline_mod.check_schema(bool(n), things), images=look or None) if n or not shots else None
            return (headline_mod.verdicts(answer, len(texts), plain, f"{before}\n{after}", n, lines=texts, sentences=sentences, facts=facts),
                    headline_mod.things_named(answer, things),
                    headline_mod.known_person(answer.get("person"), facts) if isinstance(answer, dict) else "")

        return write, check

    # ------------------------------------------------------------------
    def _run_finished(self, ctx: StageContext, opts: AutoclipOptions, prior: dict) -> dict:
        """A ready-made vertical edit (`finished_edit`): the whole file as one clip with our hook and card."""
        ingest, events = prior["ingest"], prior["events"]
        clips = prior["score"]["clips"]
        if not clips:
            raise StageError("autoclip: no finalists.")
        media = ingest["media_path"]
        duration = round(float(ingest["probe"]["duration_sec"]), 3)
        if duration < float(opts.min_length_s) - 1e-6:
            raise StageError(f"autoclip: no clip passed the profile rules (finished edit: too_short, {duration:g} s).")
        duration = min(duration, float(opts.max_length_s))
        words = words_between(flatten_words(prior["diarize"]["segments"]), 0.0, duration)
        i = max(range(len(clips)), key=lambda k: float(clips[k].get("score") or 0.0))
        try:
            client = _make_client(ctx.settings.llm_mode, lambda msg: ctx.emit(-1, msg))
        except llm_mod.LlmError as err:
            raise StageError(str(err)) from err
        llm = _Llm(client, ctx.emit)
        ctx.emit(0.4, "Planning the hook for a finished edit…")
        title = f"{opts.title or ingest.get('title') or ''} (footage: {finished.footage_name(media)})"
        item = {"index": i, "kind": "single", "duration": duration, "before": "", "sentences": sentences_of(words)}
        prompt = orig.plan_prompt([item], title, opts.brief_text, opts.niche, False, opts.reference_hooks,
                                  info_card=opts.info_card, wording=_wording(opts), frames=True, channel=opts.source_channel)
        shots = finished.jpegs(finished.sample_frames(media, 0.0, duration, count=8))
        plan = llm.json(prompt + finished.note(False, opts.info_card), orig.plan_schema(opts.info_card, single=True, frames=True), images=shots)
        if not isinstance(plan, dict) or not all(k in plan for k in orig.plan_required(opts.info_card, frames=True)):
            raise StageError("autoclip: the plan call for the finished edit gave no usable answer.")
        unit = {
            "index": i, "kind": "single", "finished_edit": True,
            "segments": [{"moment": i, "start": 0.0, "end": duration}],
            "start": 0.0, "end": duration, "duration": duration,
            "hook": {"feature_score": 0.0}, "needs_context": False,
            "length": {"duration": duration, "bucket": lengths.bucket_of(duration), "requested_bucket": None, "bucket_met": True},
            "payoff_end": None, "ends_within_2s_of_payoff": False, "storyline": None, "plan": plan,
            "frame1": None, "track_card": None, "loop": False, "cut_plan": None, "_words": words,
        }
        reasons = []
        if plan.get("violates_brief"):
            reasons.append("violates_brief")
        if plan.get("sponsor_read") and not opts.allow_sponsor_read:
            reasons.append("sponsor_read")
        picker = self._required_picker(llm, unit, [], title, opts, shots) if opts.required_hooks else None
        desk = None if opts.required_hooks else self._desk(llm, unit, [], title, opts, shots, media)
        why = "" if reasons else self._layers(unit, opts, False, ctx.job_dir / "vo", i, title, finished.windows(duration),
                                              seen=bool(shots) and llm.sees_images,
                                              desk=desk, pick_required=picker)
        if why:
            reasons.append(why)
        if reasons == [headline_mod.NONE] and opts.headline_optional and not opts.required_hooks and not opts.hook_must_contain:
            reasons = []
            unit["headline_missing"] = True
            unit["hook_texts"] = {}
            unit["hook_overlay"] = None
            unit["hook_archetype"] = None
        if reasons:
            raise StageError(f"autoclip: no clip passed the profile rules (finished edit: {','.join(reasons)}).")

        (h0, h1), _card = finished.windows(duration)
        h0, h1 = _hook_span((h0, h1), duration, opts)
        v = variety.assign(opts.rotation_offset, opts, ctx.settings.caption_preset, list(unit["hook_texts"]), None)
        unit.update(v)
        arche = v["hook_archetype"]
        window = (h0, h1) if opts.info_card else (0.0, duration)
        self._show_headline(unit, arche if opts.hook_overlay else None, window)
        if unit["hook_overlay"]:
            unit["hook_overlay"]["center_y"] = finished.pick_spot(finished.sample_frames(media, *window))
        if unit["card"]:
            unit["card_style"] = finished.card_style(v["card_style"], unit["card"]["text"], opts.card_styles)
            unit["card"].update(
                style=unit["card_style"],
                center_y=finished.pick_spot(finished.sample_frames(media, unit["card"]["start"], unit["card"]["end"])),
            )
        unit["muted_pass"] = None
        unit["muted_note"] = "finished edit: the source carries its own captions"
        unit["rotation_k"] = opts.rotation_offset
        unit["rank"] = 0
        unit["variety"] = {
            "caption_preset": v["caption_preset"], "card_style": unit["card_style"] if unit["card"] else None,
            "hook_archetype": arche, "vo": False, "music_id": None, "music_license": None,
        }
        scene_path = ctx.job_dir / "scenes.json"
        scene_times = json.loads(scene_path.read_text()) if scene_path.exists() else []
        self._score(unit, clips[i], words, events["timeline"], scene_times, opts)
        unit["best_platform"] = "any"  # a whole short edit suits every platform the campaign takes
        if isinstance(clips[i].get("research_basis"), dict):
            unit["research_basis"] = clips[i]["research_basis"]
        self._finish_evidence(unit)
        for key in ("_words", "hook_texts", "_may_graphic", "_headlines", "_facts"):
            unit.pop(key, None)
        two = float(len(unit["layer_types"]) >= 2)
        return {
            "profile": "autoclip", "finished_edit": True, "options": opts.to_json(),
            "options_fingerprint": options_fingerprint(ctx.settings.autoclip),
            "units": {str(i): unit}, "order": [i],
            "rejected": {
                str(k): {"reasons": ["finished_edit_used_whole"], "start": c["start"], "end": c["end"]}
                for k, c in enumerate(clips) if k != i
            },
            "consumed": {}, "storyline_edits": [], "two_layer_share": two, "originality_share": two,
            "vo_engine": None, "llm_calls": llm.calls, "llm_failures": llm.failures,
        }

    # ------------------------------------------------------------------
    def _guard_unit(self, unit: dict, media: str, media_dur: float | None, opts: AutoclipOptions,
                    words: list[dict], timeline: list[dict], *, loudness=None, curve=None) -> str | tuple:
        """R1 for a spoken unit: no dark or silent opening, no long dark run without text. Moves the
        first segment's start (and end) and records `start_guard`; returns a rejection reason or ''."""
        seg = unit["segments"][0]
        unit["start_guard"] = {"trimmed_s": 0.0, "reason": None}
        start, end = float(seg["start"]), float(seg["end"])
        read_end = min(end + PROBE_EXTRA_S, media_dur) if media_dur else end + PROBE_EXTRA_S
        try:
            probe = probe_mod.Probe.load(media, start, read_end)
        except Exception:  # noqa: BLE001
            probe = None
        if probe is None:
            return ""
        is_tight_single = bool(opts.tighten and unit["kind"] == "single")
        src_words = words_between(words, start, end) if is_tight_single else (unit.get("_words") or [])
        # text on screen: the caption words (gaps up to 0.6 s bridge), the hook overlay's opening seconds
        spans: list[tuple[float, float]] = []
        for w in sorted(src_words, key=lambda x: float(x["start"])):
            a, b = float(w["start"]), float(w["end"])
            if spans and a - spans[-1][1] <= 0.6:
                spans[-1] = (spans[-1][0], max(spans[-1][1], b))
            else:
                spans.append((a, b))
        spans.append((start, start + cards.HOOK_END_S))
        if is_tight_single:
            for ca, cb in (unit.get("tightening") or {}).get("cuts") or []:
                spans.append((float(ca), float(cb)))
        min_len = min(opts.min_length_s, opts.max_length_s)
        guard_max_len = max(float(opts.max_length_s), end - start) if is_tight_single else float(opts.max_length_s)
        res = guard.guard_window(
            probe, start, end, min_len=min_len, max_len=guard_max_len,
            media_end=media_dur, text_spans=spans,
        )
        if not res.ok:
            return res.reject
        unit["start_guard"] = res.start_guard()
        if abs(res.start - start) < 1e-6 and abs(res.end - end) < 1e-6:
            return ""
        prev_hook = unit.get("hook")
        eval_words = (
            [w for w in words if float(w["start"]) >= res.start]
            if (abs(res.start - start) < 1e-6 and (prev_hook or {}).get("trimmed"))
            else words
        )
        kept_spans = [tuple(x) for x in (unit.get("_kept_pause_spans") or [])]

        def keep_ids_for(pauses: list[tighten_mod.Pause]) -> list[str]:
            if not kept_spans:
                return []
            return [
                p.id for p in pauses
                if any(abs(p.start - sa) < 1e-6 and abs(p.end - sb) < 1e-6 for sa, sb in kept_spans)
            ]

        ps_guard = tighten_mod.find_pauses(words, res.start, res.end) if is_tight_single else []
        h = hook_mod.evaluate_hook(
            eval_words, res.start, res.end, timeline,
            allow_sponsor_read=opts.allow_sponsor_read,
            tighten=is_tight_single, loudness=loudness, curve=curve,
            keep_ids=keep_ids_for(ps_guard),
        )
        if h.rejected:
            return "start_guard_hook"
        if abs(res.start - start) < 1e-6 and (prev_hook or {}).get("trimmed") and not h.trimmed:
            h.trimmed = list(prev_hook["trimmed"])
        _keep_reanchor(h, prev_hook)
        new_start = round(h.start, 3)
        seg["start"], seg["end"] = new_start, round(res.end, 3)
        unit["hook"] = h.to_json()
        unit["needs_context"] = h.needs_context
        if unit["kind"] == "single":
            unit["start"], unit["end"] = new_start, seg["end"]
            if opts.tighten:
                def guard_tplan_for(a: float, b: float) -> tighten_mod.TightenPlan:
                    ps = tighten_mod.find_pauses(words, a, b)
                    return tighten_mod.plan_cuts(
                        ps, a, b, events=timeline, loudness=loudness, curve=curve,
                        keep_ids=keep_ids_for(ps),
                    )

                tplan = guard_tplan_for(h.start, res.end)
                if tplan.duration < min_len - 1e-9:
                    return "start_guard_too_short"
                if tplan.duration > float(opts.max_length_s) + 1e-9:
                    return "too_long"
                _, tplan, cut_end_r, ext_end_r, wordless_rej, ext_rej_r = _wordless_gate_ext(
                    h.start, res.end, tplan, guard_tplan_for, words, timeline,
                    opts.min_length_s, unit.get("payoff_end"), opts.max_length_s,
                )
                if wordless_rej is not None:
                    return ("wordless_mid", wordless_rej)
                if cut_end_r is not None:
                    seg["end"] = cut_end_r
                    unit["end"] = cut_end_r
                    unit["wordless_cut_end"] = cut_end_r
                    unit.pop("wordless_extended_end", None)
                    unit.pop("_ext_orig_end", None)
                    unit.pop("_ext_reject", None)
                elif ext_end_r is not None:
                    orig_before = unit.get("_ext_orig_end", round(res.end, 3))
                    seg["end"] = ext_end_r
                    unit["end"] = ext_end_r
                    unit["wordless_extended_end"] = ext_end_r
                    unit.pop("wordless_cut_end", None)
                    unit["_ext_orig_end"] = orig_before
                    unit["_ext_reject"] = ext_rej_r
                elif "_ext_orig_end" in unit and seg["end"] <= float(unit["_ext_orig_end"]) + 1e-9:
                    unit.pop("wordless_extended_end", None)
                    unit.pop("_ext_orig_end", None)
                    unit.pop("_ext_reject", None)
                tj = tplan.to_json()
                tj["keep_ranges"][0][0] = new_start
                tj["keep_ranges"][-1][1] = seg["end"]
                unit["duration"] = round(tplan.duration, 3)
                unit["keep_ranges"] = tj["keep_ranges"]
                unit["tightening"] = tj
                unit["_words"] = tighten_mod.remap_words(words, tplan)
            else:
                unit["duration"] = round(seg["end"] - new_start, 3)
                unit["_words"] = words_between(words, new_start, seg["end"])
            length = unit.get("length") or {}
            req_bucket = length.get("requested_bucket") or ""
            lo, hi = DEFAULT_BUCKETS.get(req_bucket, (opts.min_length_s, opts.max_length_s))
            lo, hi = max(lo, opts.min_length_s), min(hi, opts.max_length_s)
            met = lo <= unit["duration"] <= hi
            length.update(
                start=new_start, end=seg["end"], duration=round(unit["duration"], 2),
                bucket=req_bucket if (met and req_bucket) else lengths.bucket_of(unit["duration"]),
                bucket_met=met if req_bucket else (lengths.bucket_of(unit["duration"]) == req_bucket),
            )
            unit["length"] = length
        else:
            unit["start"] = new_start
            unit["duration"] = round(sum(x["end"] - x["start"] for x in unit["segments"]), 3)
            # the words left in all pieces: the card may quote no other (CARD13)
            unit["_words"] = [w for x in unit["segments"] for w in words_between(words, x["start"], x["end"])]
        return ""

    # ------------------------------------------------------------------
    @staticmethod
    def _drop_duplicates(ranked: list[int], kept: dict[int, dict], reject) -> None:
        """Of two clips that share more than 5 s of footage, or one headline text, one stays: the one with the better headline, or, when the
        headlines have no score, the higher scoring clip (`ranked` is best first)."""
        survivors: list[int] = []
        for i in sorted(ranked, key=lambda x: _headline_score(kept[x]), reverse=True):  # stable: of equals the higher scoring clip
            others = [kept[x] for x in survivors if not _neighbour_conflict(kept[i], kept[x])]
            dup = guard.duplicate_of(kept[i], others)
            if dup:
                reject(i, dup[1], duplicate_of=dup[0])
                ranked.remove(i)
                kept.pop(i)
            else:
                survivors.append(i)

    # ------------------------------------------------------------------
    def _plan(self, llm: _Llm, items: list[dict], title: str, opts: AutoclipOptions) -> dict[int, dict]:
        out: dict[int, dict] = {}
        texts = ("context_card", "card_proof") if opts.info_card else ()
        wording = _wording(opts)
        want_vo = bool(not opts.hook_first and opts.vo and voice.available(opts.vo_engine))
        rules = {"hook_first": opts.hook_first,
                 "literal_visuals": opts.picture_layout == "full" and opts.graphics and not opts.info_card}
        for a in range(0, len(items), PLAN_BATCH):
            chunk = items[a : a + PLAN_BATCH]
            left = list(chunk)
            if len(chunk) > 1:
                ans = llm.json(orig.plan_prompt(chunk, title, opts.brief_text, opts.niche, want_vo, opts.reference_hooks,
                                                info_card=opts.info_card, wording=wording, **rules), orig.plan_schema(opts.info_card, **rules))
                if isinstance(ans, dict):
                    by_index = llm_mod.entries_by_index(
                        ans, lambda e: orig.plan_entry_ok(e, opts.info_card) and _texts_ok(e, *texts))
                    left = []
                    for it in chunk:
                        e = by_index.get(it["index"])
                        if e is None:
                            left.append(it)
                        else:
                            out[it["index"]] = e
            for it in left:
                ans = llm.json(orig.plan_prompt([it], title, opts.brief_text, opts.niche, want_vo, opts.reference_hooks,
                                                info_card=opts.info_card, wording=wording, **rules), orig.plan_schema(opts.info_card, single=True, **rules))
                if isinstance(ans, dict) and all(k in ans for k in orig.plan_required(opts.info_card)):
                    out[it["index"]] = ans
        return out

    def _cards_from_cut(self, llm: _Llm, units: dict[int, dict], writer_saw: dict[int, str], title: str,
                        opts: AutoclipOptions) -> None:
        """The plan call saw the whole moment, the clip is often a part of it. A card of such a clip is written again from
        the words that are left, in one call for all of them. Without a usable answer the clip has no card (CARD13)."""
        items = []
        for i, unit in units.items():
            plan, text = unit.get("plan") or {}, plain_text(unit.get("_words", []))
            if plan and card_facts.words(text) != card_facts.words(writer_saw.get(i)):
                items.append({"index": i, "text": text, "hooks": list(self._hook_texts(plan, opts).values())})
        if not items:
            return
        cards_by_index: dict[int, dict] = {}
        for _attempt in (1, 2):  # one failed call must not cost every clip of the source its card
            left = [it for it in items if it["index"] not in cards_by_index]
            if not left:
                break
            ans = llm.json(orig.cards_prompt(left, title, opts.brief_text), orig.CARDS_SCHEMA)
            cards_by_index = {**llm_mod.entries_by_index(
                ans, lambda e: isinstance(e.get("context_card"), str) and _texts_ok(e, "card_proof")), **cards_by_index}
        for it in items:
            new = cards_by_index.get(it["index"]) or {}
            plan, card = units[it["index"]]["plan"], new.get("context_card") or ""
            units[it["index"]]["plan"] = {
                **plan, "context_card": card, "card_proof": new.get("card_proof") or "",
                # a new card is judged by the rules, not by what the plan said of the old one; no new card is no card tried
                "card_adds_info": bool(card.strip()) or bool(plan.get("card_adds_info")),
            }

    # ------------------------------------------------------------------
    def _story_unit(self, edit, words, timeline, clips, hooks, opts, moment_sents=None) -> dict | None:
        segments: list[dict] = []
        parts: list[list[dict]] = []
        for n, seg in enumerate(edit.segments):
            seg_words = words_between(words, seg.start, seg.end)
            if n == 0:
                # A first sentence that the solo hook trim already shortened starts from the moment's
                # original start again (or its re-anchored start), so the mid-sentence rule judges the
                # true opening word.
                m_hook = hooks[seg.moment]
                base_start = m_hook.start if m_hook.reanchored else clips[seg.moment]["start"]
                eval_start = base_start if seg.first_sentence == 0 else seg.start
                eval_words = (
                    [w for w in words if float(w["start"]) >= m_hook.start]
                    if (m_hook.reanchored and m_hook.trimmed and seg.first_sentence == 0)
                    else words
                )
                h = hook_mod.evaluate_hook(eval_words, eval_start, seg.end, timeline, allow_sponsor_read=opts.allow_sponsor_read)
                if seg.first_sentence > 0:
                    sent_words = (
                        moment_sents[seg.moment][seg.first_sentence].words
                        if moment_sents and seg.moment in moment_sents
                        else (sentences_of(seg_words)[0].words if seg_words else [])
                    )
                    veto = hook_mod.later_start_veto(sent_words, h, m_hook.feature_score)
                    if veto is not None:
                        self._story_unit_why = veto
                        return None
                elif h.rejected:
                    self._story_unit_why = h.reasons[0] if h.reasons else "invalid"
                    return None
                if m_hook.reanchored and m_hook.trimmed and seg.first_sentence == 0 and not h.trimmed:
                    h.trimmed = list(m_hook.trimmed)
                _keep_reanchor(h, m_hook)
                start, hook_json, needs_ctx = h.start, h.to_json(), h.needs_context
            else:
                cut = hook_mod.count_leading_junk(seg_words)
                if cut and len(seg_words) - cut >= 3:
                    start = max(seg.start, float(seg_words[cut]["start"]) - hook_mod.LEAD_PAD_S)
                else:
                    start = seg.start
            segments.append({"moment": seg.moment, "start": round(start, 3), "end": round(seg.end, 3)})
            parts.append(words_between(words, start, seg.end))
        sents = sentences_of(_story_words(parts))
        duration = sum(s["end"] - s["start"] for s in segments)
        return {
            "index": edit.segments[0].moment,
            "kind": "storyline",
            "segments": segments,
            "start": segments[0]["start"],
            "end": segments[-1]["end"],
            "duration": round(duration, 3),
            "hook": hook_json,
            "needs_context": needs_ctx,
            "storyline": {
                "reason": edit.reason, "relation": edit.relation, "moments": [s["moment"] for s in segments],
            },
            "payoff_end": segments[-1]["end"],
            "ends_within_2s_of_payoff": True,
            "_words": [w for p in parts for w in p],
            "_sentences": sents,
        }

    # ------------------------------------------------------------------
    def _solo_unit(
        self, i, clip, h, sents, plan, bucket, words, timeline, opts,
        *, loudness=None, curve=None, shown_pauses: dict[str, tuple[float, float]] | None = None,
    ) -> dict | str | tuple:
        if not sents:
            return "no_sentences"
        try:
            pi = int(plan.get("payoff_sentence", -1))
        except (TypeError, ValueError, OverflowError):
            pi = -1
        if 0 <= pi < len(sents):
            end_idx = pi
        else:
            ends = [s.index for s in sents if s.end <= clip["end"] + 0.01]
            end_idx = ends[-1] if ends else len(sents) - 1
        payoff_known = 0 <= pi < len(sents)
        opening: dict = {}
        if opts.hook_first:
            indices = [plan.get(key) for key in ("opening_sentence", "strongest_sentence", "closing_sentence")]
            if any(type(i) is not int for i in indices) or not 0 <= indices[0] <= indices[1] <= indices[2] < len(sents):
                return "hook_first_no_context_safe_plan"
            first, best, end_idx = indices
            if sents[best].start >= float(clip["end"]):
                return "hook_first_no_context_safe_plan"
            opening = {
                "spoken_hook": {"text": sents[best].text, "source_start_s": sents[best].start, "source_end_s": sents[best].end},
                "spoken_context": [sents[first].start, sents[end_idx].end],
            }
            hook_start = max(float(clip["start"]), sents[first].start - hook_mod.LEAD_PAD_S)
            if first:
                hook_start = max(hook_start, sents[first - 1].end)
            h = hook_mod.evaluate_hook(words, hook_start, lengths.end_time_for(sents, end_idx), timeline,
                                       allow_sponsor_read=opts.allow_sponsor_read)
            if h.rejected or h.needs_context or h.start > sents[first].start + 0.001:
                return "hook_first_no_context_safe_start"
            payoff_known = pi == end_idx
        vetoes: list[dict] = []

        kept_spans: list[tuple[float, float]] = []
        if opts.tighten and shown_pauses:
            raw_kp = plan.get("keep_pauses")
            if isinstance(raw_kp, list):
                for pid in raw_kp:
                    if isinstance(pid, str) and pid in shown_pauses:
                        span_ab = shown_pauses[pid]
                        if span_ab not in kept_spans:
                            kept_spans.append(span_ab)

        def keep_ids_for(pauses: list[tighten_mod.Pause]) -> list[str]:
            if not kept_spans:
                return []
            return [
                p.id for p in pauses
                if any(abs(p.start - sa) < 1e-6 and abs(p.end - sb) < 1e-6 for sa, sb in kept_spans)
            ]

        def tplan_for(a: float, b: float) -> tighten_mod.TightenPlan:
            ps = tighten_mod.find_pauses(words, a, b)
            return tighten_mod.plan_cuts(
                ps, a, b, events=timeline, loudness=loudness, curve=curve, keep_ids=keep_ids_for(ps)
            )

        def start_ok(k: int) -> bool:
            e_long = lengths.end_time_for(sents, end_idx)
            short = (
                tplan_for(sents[k].start, e_long).duration
                if opts.tighten
                else (e_long - sents[k].start)
            ) < 20.0
            e = lengths.end_time_for(sents, end_idx, short=short)
            ps_k = tighten_mod.find_pauses(words, sents[k].start, e) if opts.tighten else []
            cand = hook_mod.evaluate_hook(
                words, sents[k].start, e, timeline,
                allow_sponsor_read=opts.allow_sponsor_read,
                tighten=opts.tighten, loudness=loudness, curve=curve,
                keep_ids=keep_ids_for(ps_k),
            )
            why = hook_mod.later_start_veto(sents[k].words, cand, h.feature_score)
            if why is not None:
                if len(vetoes) < lengths.START_VETOES_MAX:
                    vetoes.append({"sentence": k, "why": why})
                return False
            return True

        fit = lengths.fit_window(
            sents, hook_start=h.start, end_idx=end_idx, bucket=bucket,
            min_s=opts.min_length_s, max_s=opts.max_length_s, start_ok=(lambda _k: False) if opening else start_ok,
            duration_of=(lambda a, b: tplan_for(a, b).duration) if opts.tighten else None,
        )
        fit.start_vetoes = vetoes
        if not fit.ok:
            return fit.reason or "length"
        final_hook = h
        if fit.first_sentence > 0:
            ps_f = tighten_mod.find_pauses(words, fit.start, fit.end) if opts.tighten else []
            final_hook = hook_mod.evaluate_hook(
                words, fit.start, fit.end, timeline,
                allow_sponsor_read=opts.allow_sponsor_read,
                tighten=opts.tighten, loudness=loudness, curve=curve,
                keep_ids=keep_ids_for(ps_f),
            )
            if final_hook.rejected:
                return final_hook.reasons[0] if final_hook.reasons else "hook"
            _keep_reanchor(final_hook, h)
            fit.start = final_hook.start
        elif opts.tighten and (
            kept_spans or h.opening_tightened or h.opening_cuts or tighten_mod.plan_cuts(
                tighten_mod.find_pauses(words, fit.start, fit.end), fit.start, fit.end,
                events=timeline, loudness=loudness, curve=curve,
            ).cuts
        ):
            # Same window start as the first evaluation; judge it again only when tightening
            # actually changes the timeline, so a unit without cuts keeps the untightened verdict.
            ps_f = tighten_mod.find_pauses(words, fit.start, fit.end)
            eval_ws = [w for w in words if float(w["start"]) >= fit.start] if h.trimmed else words
            final_hook = hook_mod.evaluate_hook(
                eval_ws, fit.start, fit.end, timeline,
                allow_sponsor_read=opts.allow_sponsor_read,
                already_trimmed=bool(h.trimmed),
                tighten=True, loudness=loudness, curve=curve,
                keep_ids=keep_ids_for(ps_f),
            )
            if h.trimmed and not final_hook.trimmed:
                final_hook.trimmed = list(h.trimmed)
            _keep_reanchor(final_hook, h)
            if final_hook.rejected:
                return final_hook.reasons[0] if final_hook.reasons else "hook"

        payoff_end = sents[end_idx].end if payoff_known else None
        if opts.tighten:
            final_tplan = tplan_for(fit.start, fit.end)
            dur = final_tplan.duration
            if dur > opts.max_length_s:
                return "over_hard_cap"
            if dur < opts.min_length_s:
                return "under_min_length"
            orig_end_r = round(fit.end, 3)
            new_end, final_tplan, wordless_cut_end, wordless_extended_end, wordless_rej, ext_rej = _wordless_gate_ext(
                fit.start, fit.end, final_tplan, tplan_for, words, timeline,
                opts.min_length_s, payoff_end, opts.max_length_s,
            )
            if wordless_rej is not None:
                return ("wordless_mid", wordless_rej)
            if wordless_cut_end is not None or wordless_extended_end is not None:
                fit.end = new_end
                dur = final_tplan.duration
            lo, hi = DEFAULT_BUCKETS.get(bucket, (opts.min_length_s, opts.max_length_s))
            lo, hi = max(lo, opts.min_length_s), min(hi, opts.max_length_s)
            met = lo <= dur <= hi
            fit._duration = dur
            fit.bucket = bucket if met else lengths.bucket_of(dur)
            fit.bucket_met = met
            tj = final_tplan.to_json()
            s_r, e_r = round(fit.start, 3), round(fit.end, 3)
            tj["keep_ranges"][0][0] = s_r
            tj["keep_ranges"][-1][1] = e_r
            payoff_out = tighten_mod.to_output_time(payoff_end, final_tplan) if payoff_end is not None else None
            out = {
                "index": i,
                "kind": "single",
                "segments": [{"moment": i, "start": s_r, "end": e_r}],
                "start": s_r,
                "end": e_r,
                "duration": round(dur, 3),
                "keep_ranges": tj["keep_ranges"],
                "tightening": tj,
                "hook": final_hook.to_json(),
                "needs_context": final_hook.needs_context,
                "length": fit.to_json(),
                "payoff_end": round(payoff_end, 3) if payoff_end is not None else None,
                "ends_within_2s_of_payoff": loop.ending_ok(dur, payoff_out),
                "storyline": None,
                "plan": plan,
                **opening,
                **({"literal_visuals": plan.get("literal_visuals")} if opts.picture_layout == "full" else {}),
                "_words": tighten_mod.remap_words(words, final_tplan),
                "_kept_pause_spans": list(kept_spans),
            }
            if wordless_cut_end is not None:
                out["wordless_cut_end"] = wordless_cut_end
            elif wordless_extended_end is not None:
                out["wordless_extended_end"] = wordless_extended_end
                out["_ext_orig_end"] = orig_end_r
                out["_ext_reject"] = ext_rej
            return out

        return {
            "index": i,
            "kind": "single",
            "segments": [{"moment": i, "start": round(fit.start, 3), "end": round(fit.end, 3)}],
            "start": round(fit.start, 3),
            "end": round(fit.end, 3),
            "duration": round(fit.end - fit.start, 3),
            "hook": final_hook.to_json(),
            "needs_context": final_hook.needs_context,
            "length": fit.to_json(),
            "payoff_end": round(payoff_end, 3) if payoff_end is not None else None,
            "ends_within_2s_of_payoff": loop.ending_ok(fit.end, payoff_end),
            "storyline": None,
            "plan": plan,
            **opening,
            **({"literal_visuals": plan.get("literal_visuals")} if opts.picture_layout == "full" else {}),
            "_words": words_between(words, fit.start, fit.end),
        }

    # ------------------------------------------------------------------
    def _layers(self, unit: dict, opts: AutoclipOptions, vo_ready: bool, vo_dir: Path, i: int, title: str,
                windows: tuple[cards.Span, cards.Span] | None = None, *, seen: bool = False, desk=None,
                pick_required=None) -> str:
        """Build the layer list of one unit (card, storyline, VO, hook text), run the
        per-clip gate. Returns a rejection reason or ''. `windows`: the (hook, card) times of a clip that does not open
        with the usual ones. `seen`: the writer was given frames of the clip (CARD15). `desk`: (write, check), the two model
        calls behind the headline (HS2, see `_desk`). The times of the card are final after
        this: only a card that will be drawn is a layer (CARD2)."""
        plan = unit.get("plan") or {}
        clip_text = plain_text(unit.get("_words", []))
        total = float(unit["duration"])
        layers: list[dict] = []
        unit["card"] = None
        unit["card_reject"] = None
        why_none = ""
        if opts.required_hooks:
            facts = headline_mod.Facts(said=clip_text, title=f"{opts.title}\n{title}", brief=opts.brief_text, seen=seen,
                                       campaign=headline_mod.campaign_of(opts), channel=opts.source_channel,
                                       must_contain=opts.hook_must_contain)
            got = headline_mod.select_required(
                opts.required_hooks, pick_required, opts.hook_archetypes,
            ) if opts.hook_overlay else headline_mod.Settled({}, headline_mod.REQUIRED_HOOK_NONE)
            unit["_headlines"], unit["_facts"], why_none = got.records, facts, got.why
            unit["headline_checked"], unit["about"] = got.checked or None, None
            unit["headline_person"] = None
            unit["muted_pass"] = True if got.records else None
            unit["muted_note"] = "required campaign hook selected verbatim (HS24)" if got.records else ""
            texts = {a: h["text"] for a, h in got.records.items()}
        elif opts.info_card:
            texts = self._hook_texts(plan, opts)
            if opts.hook_must_contain and not texts:
                why_none = headline_mod.HOOK_MUST_CONTAIN
        else:  # the headline is judged against the finished cut (HS2)
            facts = headline_mod.Facts(said=clip_text, title=f"{opts.title}\n{title}", brief=opts.brief_text, seen=seen,
                                       campaign=headline_mod.campaign_of(opts), channel=opts.source_channel,
                                       must_contain=opts.hook_must_contain)
            got = headline_mod.settle(
                *desk, opts.hook_archetypes, unit.get("_words", []), facts,
                lambda t: hook_mod.reference_hook_conflict(t, opts.reference_hooks),
                mask_swears=opts.mask_swears,
            ) if desk and opts.hook_overlay else headline_mod.Settled({})
            unit["_headlines"], unit["_facts"], why_none = got.records, facts, got.why
            unit["headline_checked"], unit["about"] = got.checked or None, got.about
            unit["headline_person"] = got.person
            unit["muted_pass"] = True if got.records else None
            unit["muted_note"] = "part of the check of the headline (HS2)" if got.records else ""
            texts = {a: h["text"] for a, h in got.records.items()}
        unit["hook_texts"] = texts
        if opts.info_card and plan.get("card_adds_info"):
            ok, text, why = orig.validate_card(
                plan.get("context_card"), clip_text, proof=plan.get("card_proof"),
                seen=seen,
                names=f"{opts.title}\n{title}\n{opts.brief_text}",
                hooks=list(texts.values()) if opts.hook_overlay else [],
            )
            first = unit["segments"][0]
            first_dur = total if unit["kind"] == "single" else (first["end"] - first["start"])
            hook_span, card_span = windows or (cards.hook_window(first_dur), cards.card_window(first_dur))
            hook_span = _hook_span(hook_span, total, opts)
            placed = cards.place_card(card_span, hook_span if opts.hook_overlay and texts else None, total) if ok else None
            if placed:
                a, b = placed
                a, b = round(a, 2), min(round(b, 2), total)  # rounding never takes the card past the clip (CARD2)
                unit["card"] = {"text": text, "start": a, "end": b}
                layers.append({"type": "card", "start_s": a, "end_s": b, "text": text, "adds_info": True})
            else:
                unit["card_reject"] = why or "no_room_after_hook"
        if unit.get("storyline"):
            offset = 0.0
            first_len = unit["segments"][0]["end"] - unit["segments"][0]["start"]
            offset = first_len
            layers.append(
                {"type": "storyline", "start_s": round(offset, 2), "end_s": round(total, 2),
                 "text": unit["storyline"]["reason"], "adds_info": True}
            )
        # commentary voiceover (R10 to R12)
        unit["vo"] = None
        if vo_ready:
            sensitive = bool(plan.get("sensitive_topic")) or voice.is_sensitive(clip_text, opts.brief_text, title)
            ok, line, ratio, why = orig.validate_vo(plan.get("vo_line"), clip_text)
            if sensitive:
                unit["vo_reject"] = "sensitive_topic"
            elif not ok:
                unit["vo_reject"] = why
            else:
                vo_dir.mkdir(parents=True, exist_ok=True)
                wav = vo_dir / f"clip_{i:02d}.wav"
                got = voice.synthesize(line, wav, opts.vo_engine, opts.vo_voice)
                if got is None:
                    unit["vo_reject"] = "synthesis_failed_or_length"
                else:
                    position = "payoff" if plan.get("vo_position") == "payoff" else "hook"
                    start = 0.25 if position == "hook" else max(0.0, total - got["duration"] - 0.15)
                    unit["vo"] = {
                        "engine": got["engine"], "voice": got["voice"], "script_text": line,
                        "transcript_overlap_ratio": round(ratio, 3), "position": position,
                        "wav": str(wav), "start_s": round(start, 2), "duration_s": got["duration"],
                    }
                    layers.append(
                        {"type": "vo", "start_s": round(start, 2), "end_s": round(start + got["duration"], 2),
                         "text": line, "adds_info": True}
                    )
        unit["layers"] = layers
        types = {l["type"] for l in layers if l["adds_info"] and l["type"] in orig.LAYER_TYPES_THAT_COUNT}
        if not opts.info_card:
            if opts.hook_overlay and texts:
                types.add(orig.HOOK)
            if opts.sfx and not unit.get("finished_edit") and retention.sfx_ready():
                types.add(orig.SFX)
        full = opts.picture_layout == "full"
        proofs = unit.get("literal_visuals")
        unit["_may_graphic"] = bool(
            opts.graphics and not opts.info_card and not unit.get("finished_edit") and (
                inserts.may_show(clip_text, next(iter(texts.values()), ""), unit.get("about") or (), opts.product_names or (),
                                 full=full, literal_visuals=proofs if isinstance(proofs, list) else ())
                or (not full and opts.cutouts and accents.may_show(clip_text))))
        unit["layer_types"] = sorted(types)
        unit["originality_planned"] = list(unit["layer_types"])
        return why_none if why_none and opts.hook_overlay else self._gate(unit, opts)

    @staticmethod
    def _gate(unit: dict, opts: AutoclipOptions) -> str:
        """Why a unit with its layers built may not ship, or ''."""
        if opts.info_card and unit.get("needs_context") and unit["card"] is None and not unit.get("storyline"):
            return "needs_context_no_card"
        if opts.hook_overlay and not unit["hook_texts"]:
            return "no_valid_hook_text" if opts.info_card else headline_mod.NONE
        if not unit["layer_types"] and not unit.get("_may_graphic"):
            return "originality_gate"
        return ""

    @staticmethod
    def _headline_record(record: dict | None, opts: AutoclipOptions) -> dict:
        """What the record says of the headline (HS2); nothing with the old card on."""
        if opts.info_card:
            return {}
        campaign = headline_mod.campaign_of(opts)
        return {"headline": record, **({"campaign_check": campaign.check} if campaign else {})}

    @staticmethod
    def _ready_made(texts: dict[str, str], opts: AutoclipOptions, title: str, names: tuple[str, ...] = ()) -> tuple[dict[str, dict], str]:
        """(headline per archetype, refusal) from our own lines for a clip without speech."""
        if not opts.hook_overlay:
            return {}, (headline_mod.REQUIRED_HOOK_NONE if opts.required_hooks else "")
        if opts.required_hooks:
            return {}, headline_mod.REQUIRED_HOOK_NONE
        if opts.info_card:
            kept = {
                a: {"text": t}
                for a, t in texts.items()
                if not opts.hook_must_contain or headline_mod._has(opts.hook_must_contain, t)
            }
            return kept, ("" if kept or not opts.hook_must_contain else headline_mod.HOOK_MUST_CONTAIN)
        return headline_mod.ready_made_all(texts, headline_mod.Facts(
            title=f"{opts.title}\n{title}", brief=opts.brief_text, campaign=headline_mod.campaign_of(opts),
            names=tuple(n for n in names if n), must_contain=opts.hook_must_contain))

    @staticmethod
    def _show_headline(unit: dict, arche: str | None, window: cards.Span) -> None:
        """Put the chosen headline on the unit, with its record."""
        unit["hook_overlay"] = None
        records = unit.get("_headlines")
        if records is None:  # the old info card, with its short opening hook
            if arche:
                unit["hook_overlay"] = _shown({"text": unit["hook_texts"][arche]}, arche, *window)
            return
        unit["headline"] = records[arche] if arche else None
        if arche:
            unit["hook_overlay"] = _shown(records[arche], arche, *window)
        campaign = unit["_facts"].campaign
        if campaign:
            unit["campaign_check"] = campaign.check

    # ------------------------------------------------------------------
    @staticmethod
    def _hook_texts(plan: dict, opts: AutoclipOptions) -> dict[str, str]:
        """Hook text variants (valid ones only); the overlay itself is chosen in the variety step."""
        texts: dict[str, str] = {}
        variants = plan.get("hook_variants") if isinstance(plan.get("hook_variants"), dict) else {}
        keep = opts.exact_texts()
        raw_ok: dict[str, str] = {}
        for arche in opts.hook_archetypes:
            raw_v = variants.get(arche)
            ok, text = orig.validate_hook_text(raw_v, mask_swears=opts.mask_swears, keep_exact=keep)
            if ok and hook_mod.reference_hook_conflict(text, opts.reference_hooks):
                ok = False  # too close to a research reference hook: that variant is dropped
            if ok and opts.hook_must_contain and not headline_mod._has(opts.hook_must_contain, text):
                ok = False
            if ok:
                texts[arche] = text
                raw_ok[arche] = str(raw_v or "")
        clean = {a: t for a, t in texts.items() if not mild_words.has_masked_word(raw_ok[a], mask_swears=opts.mask_swears, keep_exact=keep)}
        if clean:
            light = {a: t for a, t in texts.items() if not mild_words.mostly_masked(raw_ok[a], mask_swears=opts.mask_swears, keep_exact=keep)}
            # MW5: a mostly masked first choice is replaced only by a wording without any masked word.
            texts = light if next(iter(texts)) in light else clean
        return texts

    # ------------------------------------------------------------------
    @staticmethod
    def _muted_opening_lines(u: dict, words: list[dict], *, tighten: bool) -> str:
        if tighten and u.get("kind") == "single" and "_words" in u:
            clip_words = [w for w in u["_words"] if float(w["start"]) >= -1e-9]
        else:
            segs = u.get("segments") or []
            if not segs:
                clip_words = []
            elif len(segs) == 1:
                seg = segs[0]
                a = float(seg["start"])
                b = float(seg["end"]) if "end" in seg and float(seg["end"]) > a else None
                clip_words = []
                for w in words:
                    ws = float(w["start"])
                    if ws < a or (b is not None and ws >= b):
                        continue
                    cw = dict(w)
                    cw["start"] = ws - a
                    cw["end"] = float(w["end"]) - a
                    clip_words.append(cw)
                clip_words.sort(key=lambda w: (float(w["start"]), float(w["end"])))
            else:
                parts: list[list[dict]] = []
                offset = 0.0
                for seg in segs:
                    a = float(seg["start"])
                    b = float(seg["end"])
                    part = []
                    for w in words:
                        ws = float(w["start"])
                        if a <= ws < b:
                            cw = dict(w)
                            cw["start"] = ws - a + offset
                            cw["end"] = float(w["end"]) - a + offset
                            part.append(cw)
                    part.sort(key=lambda w: (float(w["start"]), float(w["end"])))
                    parts.append(part)
                    offset += b - a
                clip_words = _story_words(parts)
        sents = sentences_of(clip_words)
        if not sents:
            return ""
        end_sent = next((s for s in sents if s.end >= 2.0 - 1e-9), sents[-1])
        return plain_text(
            [
                w
                for s in sents[: end_sent.index + 1]
                for w in s.words
                if 0.0 <= float(w["start"]) < MUTED_OPENING_MAX_S - 1e-9
            ]
        )

    def _muted_pass(self, llm: _Llm, kept: dict, words: list[dict], ranked: list[int],
                    reference_hooks: list[str] | None = None, *, tighten: bool = False,
                    must_contain: str = "") -> None:
        """Muted-playback check (faceless.md R2, R3, R4): would the point land with sound off?

        Programmatic part: first word within 0.7 s (hook rules), no intro or greeting in
        the first 2 s (hook rules). Judged part: an LLM reads what a muted viewer sees in the
        first 2 s (hook text plus the caption words) and says whether the point is understandable,
        or rewrites the hook text from the opening lines. Text-only judge: frames are not shown to
        a vision model yet. A failed LLM call leaves `muted_pass` None (unverified), not False."""
        rows = []
        for i in ranked:
            u = kept[i]
            if not u.get("hook_overlay"):
                u["muted_pass"] = None
                continue
            if u["hook_overlay"].get("exact"):
                u["muted_pass"] = True
                continue
            if tighten and u.get("kind") == "single" and "_words" in u:
                captions = plain_text([w for w in u["_words"] if 0.0 <= float(w["start"]) < 2.0])
            else:
                a = u["segments"][0]["start"]
                captions = plain_text([w for w in words if a <= float(w["start"]) < a + 2.0])
            opening = self._muted_opening_lines(u, words, tighten=tighten)
            rows.append((i, u["hook_overlay"]["text"], captions, opening))
        if not rows:
            return
        prompt = (
            "A viewer watches short vertical clips with the sound OFF. For each clip below they see only the hook text on "
            "screen and the captions of the first 2 seconds. Say whether the point of the clip is understandable from "
            "exactly that, and why. If not, write a better hook text of 3 to 8 words that reads as a complete phrase and uses only "
            "what the opening lines say.\n\n"
            + "\n\n".join(f"=== Clip {i} ===\nHook text: {h}\nCaptions, first 2 seconds: {c}\nOpening lines: {o}" for i, h, c, o in rows)
            + "\n\nReturn one entry per clip with its index copied exactly."
        )
        ans = llm.json(prompt, orig.MUTED_SCHEMA)
        by_index = llm_mod.entries_by_index(
            ans, lambda e: isinstance(e.get("understandable"), bool) and _texts_ok(e, "rewrite"))
        for i, _text, _, opening in rows:
            u = kept[i]
            e = by_index.get(i)
            if e is None:
                u["muted_pass"] = None
                u["muted_note"] = "not verified (judge call failed)"
                continue
            if e.get("understandable"):
                u["muted_pass"] = True
                u["muted_note"] = str(e.get("reason", ""))[:200]
                continue
            ok, rewrite = orig.validate_hook_text(e.get("rewrite"))
            if ok and hook_mod.reference_hook_conflict(rewrite, reference_hooks):
                ok = False
            if ok and must_contain and not headline_mod._has(must_contain, rewrite):
                ok = False
            if ok and orig.is_mid_sentence_echo(rewrite, opening):
                u["muted_pass"] = True
                u["muted_rewritten"] = False
                u["muted_note"] = "rewrite refused: mid_sentence_echo"
            elif ok:
                u["hook_overlay"]["text"] = rewrite
                u["muted_pass"] = True
                u["muted_note"] = "hook text rewritten by the muted judge: " + str(e.get("reason", ""))[:160]
                u["muted_rewritten"] = True
                # the card was judged against the old text (CARD11)
                if u.get("card") and card_facts.repeats_hook(u["card"]["text"], [rewrite]):
                    u.update(cards.with_card(u, None))
                    u["card_reject"] = "repeats_hook"
                    u["originality_planned"] = list(u["layer_types"])
                    u["_layer_taken"] = True
            else:
                u["muted_pass"] = False
                u["muted_reject"] = str(e.get("reason", ""))[:200] or "not understandable muted"

    # ------------------------------------------------------------------
    def _finish_evidence(self, unit: dict) -> None:
        """Layer list including the hook text, added-value seconds and ratio (faceless.md section 5)."""
        total = float(unit["duration"])
        layers = list(unit["layers"])
        hook = unit.get("hook_overlay")
        if hook:
            layers.insert(
                0,
                {"type": "text_info", "start_s": hook["start"], "end_s": hook["end"], "text": hook["text"],
                 "adds_info": orig.HOOK in unit["layer_types"], "role": "headline" if hook.get("held") else "hook_overlay",
                 "archetype": hook["archetype"]},
            )
        unit["layers"] = layers
        unit["added_value_seconds"], unit["added_value_ratio"] = cards.added_value(layers, total)

    # ------------------------------------------------------------------
    def _score(self, unit: dict, clip: dict, words, timeline, scene_times, opts: AutoclipOptions) -> None:
        t1 = clip.get("t1_raw") or {}
        plan = unit.get("plan") or {}
        hook01 = 0.4 * float(unit["hook"].get("feature_score", 0.0))
        hook01 += 0.6 * (orig.clamp10(t1.get("hook")) / 10.0) if t1 else 0.6 * float(unit["hook"].get("feature_score", 0.0))
        self_contained = 1.0 if (t1.get("self_contained", True) or unit.get("storyline")) else 0.3
        payoff01 = 0.5 * self_contained + 0.5 * orig.clamp10(plan.get("payoff_complete")) / 10.0
        send_llm = orig.clamp10(plan.get("sendability")) / 10.0
        send_t1 = max(orig.clamp10(t1.get(k)) for k in ("funniness", "shock", "value")) / 10.0 if t1 else send_llm
        send01 = 0.75 * send_llm + 0.25 * send_t1
        loop01 = loop.loop_potential(unit["duration"], bool(unit.get("ends_within_2s_of_payoff")), loop.wants_loop(unit["duration"]))
        pacing01 = rubric.pacing_score(
            _speech_rate(unit.get("_words", []), unit["duration"]), _early_change(scene_times, timeline, unit["start"])
        )
        niche01 = orig.clamp10(plan.get("niche_fit")) / 10.0 if (opts.niche or opts.brief_text) else 0.5
        total, parts = rubric.prepublish_score(
            hook=min(1.0, hook01), payoff=payoff01, sendability=send01, loop=loop01,
            pacing=pacing01, niche_fit=niche01, weights=opts.prepublish_weights,
        )
        unit["prepublish_score"] = total
        unit["score_parts"] = parts
        unit["base_score"] = clip.get("score")
        unit["best_platform"] = clip.get("best_platform")

    @staticmethod
    def _trim_plan(unit: dict, opts: AutoclipOptions) -> None:
        """What the record keeps of the plan answer, once the layers are built."""
        plan = unit.get("plan") or {}
        texts = ("context_card", "card_proof") if opts.info_card else ()
        unit["plan"] = {k: plan.get(k) for k in ("sendability", "niche_fit", "payoff_complete", "payoff_sentence", *texts)}
