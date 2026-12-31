# Engine Invariant Catalogue

Formal specification of properties that must hold for every input to `publikclip_pipeline.autoclip_profile`.

## Notation

### Objects and Functions

- **Time:** real numbers `t ∈ ℝ` (seconds).
- **Interval:** `I = [a, b] ⊂ ℝ` with `a < b` and length `|I| = b - a`. For any two intervals `I = [a, b]` and `J = [c, d]`, their overlap length is `|I ∩ J| = max(0, min(b, d) - max(a, c))`.
- **Window:** `W = [s, e]` with `s < e`.
- **Keep ranges and cuts:** finite sequences of intervals `K = (K_1, ..., K_n)` with `K_i = [k_{i,0}, k_{i,1}]`, and `C = (C_1, ..., C_m)` with `C_j = [c_{j,0}, c_{j,1}]`.
- **Words:** finite sequence `words = (w_1, ..., w_r)` of tuples `w_i = ([w_{i,0}, w_{i,1}], text_i)` ordered in time (`w_{i,1} ≤ w_{i+1,0}`). After the long-word clamp, `W_clamped = clamp_long_words(words, L)`.
- **Sentences:** finite sequence `S = (s_1, ..., s_k) = text.sentences_of(words)`, where each `s_i = ([s_{i,0}, s_{i,1}], words_i)` carries its interval and word subsequence.
- **Loudness curve:** function `L : [0, T] → ℝ ∪ {-∞}` from time to dBFS sampled on a uniform grid of step `grid_sec > 0`. Given `L` and `[s, e]`, `R = tighten.silent_runs(L, s, e)` is the sorted sequence of maximal silent intervals in `[s, e]` whose level lies below `GAP_SILENCE_DBFS`.
- **Events:** finite set `E` of tuples `(type, [a, b])`; non-speech events are `E_ns = {ev ∈ E : ev.type ≠ "pause"}`.
- **Pauses and tightening plan:** `P_in = tighten.find_pauses(W_clamped, s, e)`. A plan `plan = (K, C, P, duration, removed_s)` from `tighten.plan_cuts` records each pause `p = ([p_s, p_e], why, C_p) ∈ P` with `why ∈ WHY_SET` and cut sequence `C_p`, where
  `WHY_SET = {"cut", "cut_partial", "event", "planned", "planned_trimmed", "not_silent", "wordless_trimmed", "short_island", "share_cap"}`.
- **Units and gate sets:** a candidate unit `u` enters the wordless gate with window `[s, e_old]`, minimum length `L_min`, and initial plan `plan_0`. On exit, `Units` is the set of kept units and `Rej_wm` is the set of rejected units carrying reason `"wordless_mid"`, with optional fields `wordless_cut_end(u)`, `wordless_extended_end(u)` (written `⊥` when absent or null), and rejection record `rec`. For a sequence of candidate units `U`, `keep(U)` denotes the subset retained after duplicate handling.
- **Perceptual hashes:** elements `a, b, c ∈ {0, 1}^64` (16-digit hexadecimal strings), with Hamming distance `d_H(a, b) = popcount(a ⊕ b) = |{k ∈ {0, ..., 63} : a_k ≠ b_k}|` (`phash.hamming`).
- **Text helpers:** `strip_q(t)` removes trailing characters in `{'’”)]}"` from token `t`; `norm(x)` maps string `x` to its sequence of lowercased, punctuation-stripped words; `echo(r, O) ∈ {false, true}` denotes `originality.is_mid_sentence_echo(r, O)`.
- **Indicators, tolerance, and rounding:** `1_P ∈ {0, 1}` is the indicator of predicate `P` (`1` if `P` holds, `0` otherwise); `ε = 10^-6` (floating-point tolerance); `round_3(x)` rounds `x` to 3 decimal places (matching `10^-3` serialized timestamp precision).

### Named Constants

| Symbol | Module constant |
| --- | --- |
| `MAX_REMOVED_SHARE` | `tighten.MAX_REMOVED_SHARE` |
| `GAP_SILENCE_DBFS` | `tighten.GAP_SILENCE_DBFS` |
| `MIN_CUT_GAP_S` | `tighten.MIN_CUT_GAP_S` |
| `OPENING_S` | `tighten.OPENING_S` |
| `OPENING_MIN_CUT_GAP_S` | `tighten.OPENING_MIN_CUT_GAP_S` |
| `MID_WORDLESS_KEEP_S` | `tighten.MID_WORDLESS_KEEP_S` |
| `SLIVER_MIN_S` | `tighten.SLIVER_MIN_S` |
| `EDGE_PAD_S` | `tighten.EDGE_PAD_S` |
| `WORD_PAD_S` | `tighten.WORD_PAD_S` |
| `LONG_WORD_S` | `tighten.LONG_WORD_S` |
| `MID_WORDLESS_MAX_S` | `tighten.MID_WORDLESS_MAX_S` |
| `WORDLESS_EXTEND_MAX_S` | `tighten.WORDLESS_EXTEND_MAX_S` |
| `WORDLESS_EXTEND_TRIES` | `tighten.WORDLESS_EXTEND_TRIES` |
| `TAIL_PAD_S` | `lengths.TAIL_PAD_S` |
| `SHORT_TAIL_PAD_S` | `lengths.SHORT_TAIL_PAD_S` |
| `OVERLAP_MAX` | `guard.OVERLAP_MAX` |
| `MIN_SPEECH_WORDS` | `music.mode.MIN_SPEECH_WORDS` |
| `SPARSE_WORDS_PER_MINUTE` | `music.mode.SPARSE_WORDS_PER_MINUTE` |
| `MIN_SHOT_S` | `autoclip_profile.probe.MIN_SHOT_S` |
| `MAX_CUTS_PER_10S` | `autoclip_profile.probe.MAX_CUTS_PER_10S` |
| `HOLD_MAX_S` | `autoclip_profile.probe.HOLD_MAX_S` |
| `FPS` | `autoclip_profile.probe.FPS` |
| `FLASH_MAX_FRAMES` | `autoclip_profile.probe.FLASH_MAX_FRAMES` |

---

## Tightening Plan (`tighten.plan_cuts`)

### T1. Partition

For every window `W = [s, e]` and resulting plan `(K, C)`:

- `∀ [a, b] ∈ K ∪ C: a < b ∧ s - ε ≤ a ∧ b ≤ e + ε`
- `∀ 1 ≤ i < |K|: k_{i,1} ≤ k_{i+1,0} + ε`
- `∀ 1 ≤ j < |C|: c_{j,1} ≤ c_{j+1,0} + ε`
- `∀ K_i ∈ K, ∀ C_j ∈ C: |K_i ∩ C_j| ≤ ε`
- `|(Σ_{i=1}^{|K|} |K_i| + Σ_{j=1}^{|C|} |C_j|) - (e - s)| ≤ ε`

Ensures the cut list neither drops nor duplicates any portion of a clip and never escapes the clip's boundaries.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T1_partition`
Evidence: generated-input test, 200 examples, derandomized.

### T2. Duration

For every plan `plan = (K, C, P, duration, removed_s)`:

- `|duration - Σ_{i=1}^{|K|} |K_i|| ≤ ε`
- `|removed_s - Σ_{j=1}^{|C|} |C_j|| ≤ ε`

Guarantees that reported clip duration and removed time agree with the actual summed lengths of kept and cut intervals.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T2_duration`
Evidence: generated-input test, 200 examples, derandomized.

### T3. Share Cap

For every window `W = [s, e]` and plan cuts `C`:

- `(Σ_{j=1}^{|C|} |C_j|) / (e - s) ≤ MAX_REMOVED_SHARE + ε`

Prevents tightening from stripping away too large a fraction of a clip and turning it into an unnatural jump-cut reel.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T3_share_cap`
Evidence: generated-input test, 200 examples, derandomized.

### T4. Words Survive

For every clamped spoken word `w = [w_0, w_1] ∈ W_clamped`:

- `∀ c ∈ C: |w ∩ c| ≤ ε`
- `∃ [k_0, k_1] ∈ K: k_0 - ε ≤ w_0 ∧ w_1 ≤ k_1 + ε`

Stops silence removal from clipping through spoken syllables or dropping words from the clip.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T4_words_survive`
Evidence: generated-input test, 200 examples, derandomized.

### T5. Cuts Are Silence

When a loudness curve `L` is given with `grid_sec ≤ WORD_PAD_S`, let `R = silent_runs(L, s, e)`. For every pause `p = ([p_s, p_e], why, C_p) ∈ P`:

- If `why = "wordless_trimmed"`:
  `|C_p| = 1`, `C_p = ([c_a, c_b])`, with
  `|c_a - (p_s + MID_WORDLESS_KEEP_S / 2)| ≤ ε`,
  `|c_b - (p_e - MID_WORDLESS_KEEP_S / 2)| ≤ ε`, and
  `|((p_e - p_s) - (c_b - c_a)) - MID_WORDLESS_KEEP_S| ≤ ε`.
- If `why = "cut_partial"`:
  Let `R_p = (r_1, ..., r_q)` be the subsequence of `R` overlapping `(p_s, p_e)` (`r_{m,1} > p_s + ε ∧ r_{m,0} < p_e - ε`). For every `[c_a, c_b] ∈ C_p`, either:
  1. `∃ [r_0, r_1] ∈ R: r_0 - ε ≤ c_a ∧ c_b ≤ r_1 + ε`, or
  2. `∃ 1 ≤ u < v ≤ q` such that `r_{u,0} - ε ≤ c_a ≤ r_{u,1} + ε`, `r_{v,0} - ε ≤ c_b ≤ r_{v,1} + ε`, and `∀ m ∈ {u, ..., v - 1}: r_{m+1,0} - r_{m,1} < SLIVER_MIN_S - 2 · EDGE_PAD_S + ε`.
- Otherwise (`why ∉ {"wordless_trimmed", "cut_partial"}`, in particular `why ∈ {"cut", "planned_trimmed"}`):
  `∀ [c_a, c_b] ∈ C_p, ∃ [r_0, r_1] ∈ R: r_0 - ε ≤ c_a ∧ c_b ≤ r_1 + ε`.

Moreover `Σ_{p ∈ P} |C_p| = |C|`.

Amended (2026-12-15): originally required every cut to lie inside a single silent run of `L`; amended to except `wordless_trimmed` pauses (the mid-clip wordless cap trims loud wordless stretches by design, leaving `MID_WORDLESS_KEEP_S`) and `cut_partial` sliver merges (adjacent silent-run cuts separated by kept slivers shorter than `SLIVER_MIN_S` merge across brief non-silent gaps shorter than `SLIVER_MIN_S - 2 · EDGE_PAD_S`).

Protects non-speech audio such as laughter, music, and reactions from being cut as silence, except where the wordless cap or sliver merge rules explicitly remove brief untranscribed spans.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T5_cuts_are_silence`
Evidence: generated-input test, 200 examples, derandomized.

### T6. Every Pause Is Accounted For

Let `P_in = find_pauses(W_clamped, s, e)` and `C_flat = concat_{p ∈ P} C_p` (preserving pause and cut order). Then:

- `|P| = |P_in|`
- `∀ p ∈ P: p.why ∈ WHY_SET`
- `|C_flat| = |C|` and `∀ j ∈ {1, ..., |C|}: |C_{flat,j,0} - C_{j,0}| ≤ ε ∧ |C_{flat,j,1} - C_{j,1}| ≤ ε`

Keeps the tightening audit trail complete so every cut on a clip maps to an explicit, classified pause decision.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T6_pauses_accounted_for`
Evidence: generated-input test, 200 examples, derandomized.

### T7. Determinism

For any tightening input tuple `x`, two evaluations `plan_1 = plan_cuts(x)` and `plan_2 = plan_cuts(x)` satisfy:

- `plan_1 = plan_2` and `to_json(plan_1) = to_json(plan_2)`

Guarantees that re-running tightening on the same clip produces identical edit points and serialized metadata.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T7_determinism`
Evidence: generated-input test, 200 examples, derandomized.

### T8. No Silence, No Change

If `∀ w ∈ words: |w| ≤ LONG_WORD_S` and every consecutive word gap `[w_{i,1}, w_{i+1,0}]` satisfies:

- `(w_{i,1} - s < OPENING_S) ⇒ (w_{i+1,0} - w_{i,1} < OPENING_MIN_CUT_GAP_S)`
- `(w_{i,1} - s ≥ OPENING_S) ⇒ (w_{i+1,0} - w_{i,1} < MIN_CUT_GAP_S)`

then `P_in = ()`, `C = ()`, `|K| = 1`, and `|k_{1,0} - s| ≤ ε ∧ |k_{1,1} - e| ≤ ε`.

Leaves tightly paced speech clips completely untouched without introducing spurious splice points.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T8_no_silence_no_change`
Evidence: generated-input test, 200 examples, derandomized.

### T9. Time Map

Given a plan `(K, C)` satisfying `T1` and `T2`, let `τ_K : [s, e] → [0, duration]` be the source-to-output time map implied by `K`, defined by `τ_K(t) = Σ_{i=1}^{|K|} |[s, t] ∩ K_i|`. Then:

- `τ_K(s) = 0` and `τ_K(e) = duration`
- `∀ t_1, t_2 ∈ [s, e]: t_1 ≤ t_2 ⇒ 0 ≤ τ_K(t_2) - τ_K(t_1) ≤ t_2 - t_1`

Guarantees that remapped captions, word timestamps, and markers remain in chronological order and never advance faster than real-time playback.

Checked by: `pipeline/tests/test_properties_tighten.py::test_T9_time_map`

Proof.
1. At `t = s`, `[s, s] ∩ K_i` has length `0` for every `i`, so `τ_K(s) = 0`.
2. At `t = e`, `T1` gives `K_i ⊆ [s, e]` for every `i`, so `[s, e] ∩ K_i = K_i` and `τ_K(e) = Σ_{i=1}^{|K|} |K_i| = duration` by `T2`.
3. For `s ≤ t_1 ≤ t_2 ≤ e`, `[s, t_2] = [s, t_1] ∪ [t_1, t_2]` with overlap `{t_1}` of length `0`, so `|[s, t_2] ∩ K_i| - |[s, t_1] ∩ K_i| = |[t_1, t_2] ∩ K_i|`, whence `τ_K(t_2) - τ_K(t_1) = Σ_{i=1}^{|K|} |[t_1, t_2] ∩ K_i|`.
4. Each summand is non-negative, giving `τ_K(t_2) - τ_K(t_1) ≥ 0`. Because the intervals `K_i` are pairwise disjoint by `T1`, the sets `[t_1, t_2] ∩ K_i` are pairwise disjoint subsets of `[t_1, t_2]`, so the sum of their lengths is at most `|[t_1, t_2]| = t_2 - t_1`, giving `τ_K(t_2) - τ_K(t_1) ≤ t_2 - t_1`. ∎

---

## Wordless Measures (`tighten.longest_wordless`, `tighten.opening_cut_count`)

### W1. Longest Wordless Bounds

Let `(lw, t_src) = longest_wordless(W_clamped, plan, E)` and let `(u_1, ..., u_r) = remap_words(W_clamped, plan)` be the kept words in output time with corresponding source intervals `(w_1, ..., w_r)`. Define the unexcused inter-word gap indices:

- `U = {i ∈ {1, ..., r - 1} : ∀ ev ∈ E_ns, |[w_{i,1}, w_{i+1,0}] ∩ ev.interval| = 0}`

Then:

- `0 ≤ lw ≤ plan.duration + ε`
- `lw + ε ≥ max({u_{i+1,0} - u_{i,1} : i ∈ U} ∪ {0})`

Amended (2026-12-15): originally compared `lw` against all consecutive kept-word gaps in output time; amended to exclude gaps overlapped in source time by a non-speech event, which do not count as wordless.

Ensures the wordless-stretch measurement stays within the clip's duration and never underreports an unexcused dead-air gap between spoken words.

Checked by: `pipeline/tests/test_properties_tighten.py::test_W1_longest_wordless_bounds`
Evidence: generated-input test, 200 examples, derandomized.

### W2. Inserting a Word Never Increases Longest Wordless

Given `(lw, t_src) = longest_wordless(W_clamped, plan, E)` with `lw > ε` and consecutive clamped words `w_i, w_{i+1}` such that `|w_{i,1} - t_src| ≤ ε` and `w_{i,1} < w_{i+1,0}`, let `w_new = ([a, b], text)` with `w_{i,1} < a < b < w_{i+1,0}` and `W' = sort(W_clamped ∪ {w_new})`. Then for the same `plan` and `E`:

- `longest_wordless(W', plan, E).lw ≤ lw + ε`

Guarantees that adding speech inside a clip's longest dead stretch never worsens its wordless score.

Checked by: `pipeline/tests/test_properties_tighten.py::test_W2_adding_word_never_increases_longest_wordless`
Evidence: generated-input test, 200 examples, derandomized.

### W3. Opening Cut Count Bounds

For every plan `plan = (K, C, ...)`:

- `opening_cut_count(plan) ∈ ℤ`
- `0 ≤ opening_cut_count(plan) ≤ |C|`

Prevents invalid opening jump-cut counts from corrupting hook smoothness scoring.

Checked by: `pipeline/tests/test_properties_tighten.py::test_W3_opening_cut_count_bounds`
Evidence: generated-input test, 200 examples, derandomized.

---

## Wordless Gate (`AutoclipStage.run`)

### G1. Single Outcome

For every unit `u` leaving the wordless gate, define the four disposition predicates:

- `Untouched(u) := u ∈ Units ∧ u ∉ Rej_wm ∧ wordless_cut_end(u) = ⊥ ∧ wordless_extended_end(u) = ⊥`
- `Shortened(u) := u ∈ Units ∧ u ∉ Rej_wm ∧ wordless_cut_end(u) ≠ ⊥ ∧ wordless_extended_end(u) = ⊥`
- `Extended(u) := u ∈ Units ∧ u ∉ Rej_wm ∧ wordless_extended_end(u) ≠ ⊥ ∧ wordless_cut_end(u) = ⊥`
- `Rejected(u) := u ∈ Rej_wm ∧ u ∉ Units ∧ wordless_cut_end(u) = ⊥ ∧ wordless_extended_end(u) = ⊥`

Then:

- `1_{Untouched(u)} + 1_{Shortened(u)} + 1_{Extended(u)} + 1_{Rejected(u)} = 1`

Ensures every clip receives a single unambiguous gate disposition and is never both kept and rejected or both shortened and extended.

Checked by: `pipeline/tests/test_properties_gate.py::test_G1_single_outcome`
Evidence: generated-input test, 200 examples, derandomized.

### G2. Safety Wordless Cap

For every kept unit `u ∈ Units` (untouched, shortened, or extended) with final window `[s, e_new]`, final tightened plan `plan_final`, and unit words `W_u = text.words_between(W_clamped, s, e_new)`:

- `round_3(longest_wordless(W_u, plan_final, E).lw) ≤ MID_WORDLESS_MAX_S`

Amended (2026-12-15): originally compared the unrounded longest wordless stretch against `MID_WORDLESS_MAX_S`; amended to compare `round_3(lw)` against `MID_WORDLESS_MAX_S` per the gate's 3-decimal rounding ruling.

Guarantees no clip leaves the gate for publishing with a mid-clip dead stretch over the allowed limit.

Checked by: `pipeline/tests/test_properties_gate.py::test_G2_safety_wordless_cap`
Evidence: generated-input test, 200 examples, derandomized.

### G3. Shortened Properties

If `Shortened(u)` holds with final end `e_new`, final plan `plan_final`, and kept words `(u_1, ..., u_r) = remap_words(W_clamped, plan_final)`:

- `|e_new - wordless_cut_end(u)| ≤ 10^-3` and `e_new < e_old - ε`
- `r ≥ 1` and `strip_q(u_r.text)` does not end with `"?"`
- `plan_final.duration ≥ L_min - ε` and `u.duration ≥ L_min - 10^-3`

Ensures a clip shortened to cut off a dead stretch actually shrinks, avoids ending on an unanswered question, and stays above the minimum length.

Checked by: `pipeline/tests/test_properties_gate.py::test_G3_shortened_properties`
Evidence: generated-input test, 200 examples, derandomized.

### G4. Extended Properties

If `Extended(u)` holds with final end `e_new`, unit words `W_u = text.words_between(W_clamped, s, e_new)`, and transcript sentences `S_all = text.sentences_of(W_clamped)`:

- `|e_new - wordless_extended_end(u)| ≤ 10^-3`
- `e_old + ε < e_new ≤ e_old + WORDLESS_EXTEND_MAX_S + TAIL_PAD_S + 10^-3`
- `|W_u| ≥ 1` and `strip_q(last(W_u).text)` does not end with `"?"`
- `∃ i ∈ {1, ..., |S_all|}, ∃ b ∈ {false, true}: |e_new - round_3(lengths.end_time_for(S_all, i, short=b))| ≤ 10^-3`

Ensures a clip extended past a dead stretch lands cleanly on a sentence boundary within the extension budget and does not end on a question.

Checked by: `pipeline/tests/test_properties_gate.py::test_G4_extended_properties`
Evidence: generated-input test, 200 examples, derandomized.

### G5. Rejected Properties

If `Rejected(u)` holds with rejection record `rec`:

- `rec.wordless_s > MID_WORDLESS_MAX_S`
- `rec.extend_tried ∈ ℤ` and `0 ≤ rec.extend_tried ≤ WORDLESS_EXTEND_TRIES`
- `extend_candidates` present in `rec` `⇒ |rec.extend_candidates| = rec.extend_tried`
- `|rec.end - round_3(e_old)| ≤ 10^-3`

Ensures rejected clips always report a stretch strictly above the cap, a bounded extension attempt log, and their original unmutated end time.

Checked by: `pipeline/tests/test_properties_gate.py::test_G5_rejected_properties`
Evidence: generated-input test, 200 examples, derandomized.

### G6. Already Within Cap Untouched

For every unit `u` with pre-gate words `W_pre = text.words_between(W_clamped, s, e_old)` and initial plan `plan_0`:

- `round_3(longest_wordless(W_pre, plan_0, E).lw) ≤ MID_WORDLESS_MAX_S ⇒ Untouched(u) ∧ |u.end - round_3(e_old)| ≤ 10^-3`

Amended (2026-12-15): originally compared the unrounded longest wordless stretch against `MID_WORDLESS_MAX_S`; amended to compare `round_3(lw)` against `MID_WORDLESS_MAX_S` per the gate's 3-decimal rounding ruling.

Prevents clips that already meet the wordless cap from being needlessly trimmed, extended, or discarded.

Checked by: `pipeline/tests/test_properties_gate.py::test_G6_already_within_cap_untouched`
Evidence: generated-input test, 200 examples, derandomized.

---

## Sentences and Ends (`text.sentences_of`, `lengths.end_time_for`)

### S1. Partition of Words

For any finite word sequence `words` and `S = (s_1, ..., s_k) = text.sentences_of(words)`:

- `∀ i ∈ {1, ..., k}: |s_i.words| ≥ 1`
- `concat(s_1.words, ..., s_k.words) = words`

Prevents sentence splitting from dropping, duplicating, reordering, or emitting empty transcript sentences.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_S1_partition_of_words`
Evidence: generated-input test, 200 examples, derandomized.

### S2. Sentence Times

For any time-ordered word sequence `words` and `S = (s_1, ..., s_k) = text.sentences_of(words)`:

- `∀ i ∈ {1, ..., k}: s_{i,0} = first(s_i.words)_0 ∧ s_{i,1} = last(s_i.words)_1`
- `∀ i ∈ {1, ..., k - 1}: s_{i,1} ≤ s_{i+1,0} + ε`

Keeps sentence timestamps aligned with spoken words and monotonically ordered for boundary selection.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_S2_sentence_times`
Evidence: generated-input test, 200 examples, derandomized.

### S3. End Time Bounds

For `S = (s_1, ..., s_k)` (`k ≥ 1`), any `i ∈ {1, ..., k}`, and `short ∈ {false, true}`, let `pad = SHORT_TAIL_PAD_S` if `short` else `TAIL_PAD_S`, and `t_end = lengths.end_time_for(S, i, short=short)`. Then:

- `s_{i,1} - ε ≤ t_end ≤ s_{i,1} + pad + ε`
- `i < k ⇒ t_end ≤ s_{i+1,0}`
- `i < k ∧ (s_{i+1,0} - s_{i,1} > 0.05 + ε) ⇒ t_end < s_{i+1,0}`

Amended (2026-12-15): originally required `t_end < s_{i+1,0}` for every non-final sentence; amended to `t_end ≤ s_{i+1,0}` with strict inequality when `s_{i+1,0} - s_{i,1} > 0.05` s, because tight inter-sentence gaps at most `0.05` s may clamp to `s_{i+1,0}`.

Gives the final word of a clip natural tail room without cutting into the start of the following sentence.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_S3_end_time_for_bounds`
Evidence: generated-input test, 200 examples, derandomized.

---

## Duplicate Handling (`guard`, `phash`)

### D1. Overlap Share Properties

For single-interval windows `A = [a_0, a_1]` and `B = [b_0, b_1]` with `a_0 < a_1` and `b_0 < b_1`, define `overlap(A, B) = |A ∩ B| / min(|A|, |B|)` (`guard.overlap_share`). Then:

- `overlap(A, B) = overlap(B, A)`
- `0 ≤ overlap(A, B) ≤ 1`
- `(a_1 ≤ b_0 ∨ b_1 ≤ a_0) ⇒ overlap(A, B) = 0`
- `(A ⊆ B ∨ B ⊆ A) ⇒ overlap(A, B) = 1`

Ensures two candidate clips are compared symmetrically and consistently when judging whether they cover the same moment.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_D1_overlap_share_properties`

Proof.
1. Both intersection and `min` are symmetric (`A ∩ B = B ∩ A`, `min(|A|, |B|) = min(|B|, |A|)`), so `overlap(A, B) = overlap(B, A)`.
2. Since `|A| > 0` and `|B| > 0`, `min(|A|, |B|) > 0`. Clearly `|A ∩ B| ≥ 0`, and since `A ∩ B ⊆ A` and `A ∩ B ⊆ B`, we have `|A ∩ B| ≤ |A|` and `|A ∩ B| ≤ |B|`, hence `0 ≤ |A ∩ B| ≤ min(|A|, |B|)` and `0 ≤ overlap(A, B) ≤ 1`.
3. If `a_1 ≤ b_0` or `b_1 ≤ a_0`, then `min(a_1, b_1) ≤ max(a_0, b_0)`, so `|A ∩ B| = max(0, min(a_1, b_1) - max(a_0, b_0)) = 0` and `overlap(A, B) = 0`.
4. If `A ⊆ B`, then `A ∩ B = A` and `|A| ≤ |B|`, so `min(|A|, |B|) = |A|` and `overlap(A, B) = |A| / |A| = 1`; the case `B ⊆ A` follows by symmetry. ∎

### D2. Kept Units Overlap Bound

For the set `Units_kept` of units retained after duplicate handling:

- `∀ u, v ∈ Units_kept, u ≠ v: overlap([u.start, u.end], [v.start, v.end]) ≤ OVERLAP_MAX + ε`

Prevents the pipeline from emitting two near-duplicate clips covering the same moment from one video.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_D2_kept_units_overlap_bound`
Evidence: generated-input test, 200 examples, derandomized.

### D3. Order Independence

For any finite sequence of candidate units `U = (u_1, ..., u_m)` with pairwise distinct scores and any permutation `π ∈ S_m`:

- `id_set(keep(u_1, ..., u_m)) = id_set(keep(u_{π(1)}, ..., u_{π(m)}))`

Guarantees that which moments survive deduplication depends on clip quality rather than candidate arrival order.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_D3_order_independence`
Evidence: generated-input test, 200 examples, derandomized.

### D4. Highest-Scoring Unit Kept

For any non-empty finite sequence of candidate units `U` with a unique highest-scoring unit `u* = argmax_{u ∈ U} score(u)`:

- `u* ∈ keep(U)`

Ensures duplicate suppression never discards the strongest clip in a video in favor of a weaker overlapping one.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_D4_highest_scoring_kept`
Evidence: generated-input test, 200 examples, derandomized.

### P1. Hamming Distance Metric

For all `a, b, c ∈ {0, 1}^64` with `d_H(a, b) = popcount(a ⊕ b)`:

- `d_H(a, b) = d_H(b, a)`
- `d_H(a, a) = 0`
- `0 ≤ d_H(a, b) ≤ 64`
- `d_H(a, c) ≤ d_H(a, b) + d_H(b, c)`

Guarantees that perceptual frame-hash distance between clips is symmetric, bounded, zero for identical frames, and consistent across comparisons.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_P1_hamming_metric`

Proof.
1. Bitwise XOR is commutative (`a ⊕ b = b ⊕ a`), so `d_H(a, b) = popcount(a ⊕ b) = popcount(b ⊕ a) = d_H(b, a)`.
2. For every bit `k`, `a_k ⊕ a_k = 0`, so `a ⊕ a = 0` and `d_H(a, a) = popcount(0) = 0`.
3. Because `{k ∈ {0, ..., 63} : a_k ≠ b_k} ⊆ {0, ..., 63}`, its cardinality satisfies `0 ≤ d_H(a, b) ≤ 64`.
4. Using `a ⊕ c = (a ⊕ b) ⊕ (b ⊕ c)`, any bit position `k` with `(a ⊕ b)_k = 0` and `(b ⊕ c)_k = 0` satisfies `(a ⊕ c)_k = 0`. Taking contrapositives yields `{k : (a ⊕ c)_k = 1} ⊆ {k : (a ⊕ b)_k = 1} ∪ {k : (b ⊕ c)_k = 1}`, and subadditivity of finite-set cardinality gives `d_H(a, c) ≤ d_H(a, b) + d_H(b, c)`. ∎

### P2. Duplicate Check Monotonicity

Define `dup(h, S, d)` (`phash.is_duplicate`) to return a witness `k ∈ S` with `d_H(h, k) ≤ d`, or `⊥` if none exists (`dup(h, S, d) ≠ ⊥ ⇔ ∃ k ∈ S: d_H(h, k) ≤ d`). For all `h ∈ {0, 1}^64`, finite sets `S, S' ⊆ {0, 1}^64`, and integers `0 ≤ d_1 ≤ d_2 ≤ 64`:

- `dup(h, ∅, d_1) = ⊥`
- `dup(h, S, d_1) ≠ ⊥ ⇒ dup(h, S, d_2) ≠ ⊥`
- `S ⊆ S' ∧ dup(h, S, d_1) ≠ ⊥ ⇒ dup(h, S', d_1) ≠ ⊥`

Guarantees that widening the match threshold or adding more known posted hashes never hides an already detected visual duplicate.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_P2_is_duplicate_monotone`

Proof.
1. Since `∅` has no elements, no `k ∈ ∅` satisfies `d_H(h, k) ≤ d_1`, so `dup(h, ∅, d_1) = ⊥`.
2. If `dup(h, S, d_1) ≠ ⊥`, there exists `k ∈ S` with `d_H(h, k) ≤ d_1`. Because `d_1 ≤ d_2`, transitivity of `≤` yields `d_H(h, k) ≤ d_2`, so `k` witnesses `dup(h, S, d_2) ≠ ⊥`.
3. If `dup(h, S, d_1) ≠ ⊥` and `S ⊆ S'`, the same witness `k ∈ S` belongs to `S'` and satisfies `d_H(h, k) ≤ d_1`, giving `dup(h, S', d_1) ≠ ⊥`. ∎

---

## Hook Echo (`originality.is_mid_sentence_echo`)

### E1. Opening Prefix Echo

Let opening text `O` consist of sentences `S_1, ..., S_k` (`k ≥ 1`), where `S_1 = (t_1, ..., t_m)` has `m ≥ 2` tokens and ends with sentence-final punctuation. Then:

- `∀ n ∈ {1, ..., m - 1}: echo(join(t_1, ..., t_n), O) = true`
- `echo(join(t_1, ..., t_m), O) = false`

Catches hook rewrites that parrot a mid-sentence prefix of a clip's opening while permitting a complete opening sentence.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_E1_opening_prefix_echo`
Evidence: generated-input test, 200 examples, derandomized.

### E2. Case and Punctuation Invariance

For any rewrite `r`, opening text `O`, and any string `r'` formed from `r` by arbitrary ASCII case changes or by deleting ASCII punctuation characters:

- `echo(r', O) = echo(r, O)`

Stops minor capitalization or punctuation edits from disguising an echoed hook fragment.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_E2_case_and_punctuation_invariance`
Evidence: generated-input test, 200 examples, derandomized.

### E3. Non-Prefix, Empty, or Longer Rewrite Is Not an Echo

Let `u = (u_1, ..., u_M) = norm(O)` and `v = (v_1, ..., v_N) = norm(r)`. Then:

- `N = 0 ⇒ echo(r, O) = false`
- `N > M ⇒ echo(r, O) = false`
- `(∃ i ∈ {1, ..., min(N, M)}: v_i ≠ u_i) ⇒ echo(r, O) = false`

Prevents the echo detector from falsely blocking original hook rewrites or empty values.

Checked by: `pipeline/tests/test_properties_text_dup.py::test_E3_non_prefix_empty_or_longer_not_echo`
Evidence: generated-input test, 200 examples, derandomized.

---

## Sparse Speech (`music.mode`, `AsrStage.run`)

Notation for this section. `w ∈ ℤ` is the word count (`word_count`, the number of aligned words over all segments); `d ∈ ℝ ∪ {+∞, -∞, NaN}` is the duration in seconds (in the stage `d = |audio| / SAMPLE_RATE`, finite and `≥ 0`). `M = MIN_SPEECH_WORDS = 10`, `S = SPARSE_WORDS_PER_MINUTE = 20.0`. `Fin(d) :⇔ d is finite ∧ d > 0` (false for NaN, ±∞, 0 and negatives). `r(w, d) = speech_rate(w, d)`. `N(w, d) = no_dialogue_reason(w, d)`.

### SP1. Decision

```
r(w, d) = 60 w / d   if w > 0 ∧ Fin(d)
        = 0.0        otherwise

N(w, d) = "no_speech"      if w < M
        = "sparse_speech"  if w ≥ M ∧ Fin(d) ∧ r(w, d) < S
        = None             otherwise
```

Equivalently, for `w ≥ M` and `Fin(d)`: `N(w, d) = "sparse_speech" ⇔ d > 3w`. For integer-valued `d` this is exact: `60.0 w` and `3 w` are exact floats and IEEE division is correctly rounded, so `d = 3w` gives `r = 20.0` exactly and is not sparse. The `Fin(d)` guard is load bearing: `r(w, +∞) = 0.0 < S`, so without it an infinite duration would read as sparse. A zero, negative, infinite or NaN duration is decided by the word count alone (`w < M` gives `"no_speech"`, else `None`).

Proof sketch of the equivalence: for `w ≥ M`, `Fin(d)`: `60w/d < 20 ⇔ 60w < 20d ⇔ 3w < d`. The integer grid `0 ≤ w ≤ 60`, `0 ≤ d ≤ 400` is checked exhaustively against `w < M → no_speech; d > 0 ∧ 3w < d → sparse_speech; else None`, and the tie `d = 3w` for every `10 ≤ w ≤ 2000`.

Stage half: `AsrStage.run` evaluates `N(w, d)` only when `fallback = "music"` (else the reason is `None`), and calls `music_moments(audio, SAMPLE_RATE)` exactly when the reason is not `None`. With the fallback off, `music_moments` is never called and a transcript with zero words is still the stage error.

Checked by: `pipeline/tests/test_properties_sparse_speech.py::test_SP1_decision_matches_the_contract`, `::test_SP1_degenerate_duration_never_gives_sparse_speech`, `::test_SP3_exhaustive_grid_w_0_to_60_d_0_to_400_whole_seconds`, `::test_SP3_the_tie_rate_exactly_20_is_never_sparse_for_every_count`, `::test_SP3_one_second_either_side_of_the_line_for_every_count`; `pipeline/tests/test_sparse_speech.py::test_SP3_degenerate_duration_never_gives_sparse_speech`, `::test_SP1_music_moments_tried_exactly_when_there_is_no_dialogue`, `::test_SP1_music_moments_never_tried_when_the_fallback_is_off`, `::test_SP1_zero_words_with_the_fallback_off_is_still_the_stage_error`, `::test_SP1_the_boundary_through_the_stage`, `::test_SP1_default_profile_never_takes_the_music_path`, `::test_the_public_reader_sees_a_music_fallback`, `::test_the_public_reader_sees_no_fallback`
Evidence: generated-input tests, 200 examples, derandomized; exhaustive integer grids as above.

### SP2. Monotonicity

- `∀ d with Fin(d), ∀ w' ≤ w: N(w, d) ≠ None ⇒ N(w', d) ≠ None`.
- `∀ w, ∀ finite d ≤ d': N(w, d) ≠ None ⇒ N(w, d') ≠ None`.
- `∀ d with Fin(d)`: `r(w + 1, d) ≥ r(w, d)` and `r(w, 2d) ≤ r(w, d)`.

Proof sketch: for `Fin(d)` the flagged words are `{w : w < M ∨ 3w < d} = {w : w < max(M, d/3)}`, a down-set in `w`; for fixed `w ≥ M` the flagged durations are `{d : d > 3w}`, an up-set in `d`; for `w < M` every duration is flagged. For a finite non-positive `d` the flag is `w < M`, which is contained in the flag at any `Fin(d')`. The rule is deliberately not monotone at `d = +∞` (`N(w, 10^9) = "sparse_speech"` but `N(w, +∞) = None` for `w ≥ M`: an unknown duration never reads as sparse); the duration property is therefore stated for finite durations only.

Checked by: `pipeline/tests/test_properties_sparse_speech.py::test_SP2_monotone_in_words`, `::test_SP2_monotone_in_duration`, `::test_SP2_speech_rate_is_monotone_the_same_way`, `::test_SP2_exhaustive_monotone_in_both_arguments_on_the_grid`; `pipeline/tests/test_sparse_speech.py::test_SP2_more_words_never_flips_sparse_back_for_fixed_duration`, `::test_SP2_longer_footage_never_flips_sparse_back_for_fixed_words`
Evidence: generated-input tests, 200 examples, derandomized; exhaustive grid `0 ≤ w < 80`, `1 ≤ d ≤ 300`.

### SP3. Pinned Values and Constants

- `M = 10` and `S = 20.0`.
- `w = 9 ⇒ N(w, d) = "no_speech"` for every `d` (including 0, negative, ±∞, NaN).
- `(w, d) = (19, 240.0)` gives `"sparse_speech"` and `r = 4.75`; `(6, d)` and `(0, d)` give `"no_speech"`; `(300, 120.0)` and `(12, 20.0)` give `None`; `(10, 30.0)` gives `None` with `r = 20.0` exactly; `(10, 30.001)` gives `"sparse_speech"`; `(10, 29.999)` gives `None`.
- For `w ∈ {10, 11, 19, 20, 33, 40, 57}`: `N(w, 3w) = None`, `N(w, 3w + 1) = "sparse_speech"`, `N(w, 3w - 1) = None`.

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP3_constants_are_the_contract`, `::test_SP3_gameplay_19_words_over_4_minutes_is_sparse_speech`, `::test_SP3_song_with_6_stray_words_is_no_speech`, `::test_SP3_two_minute_talk_with_300_words_is_speech`, `::test_SP3_twelve_words_in_twenty_seconds_is_speech`, `::test_SP3_nine_words_is_no_speech_at_any_duration`, `::test_SP3_ten_words_at_exactly_twenty_per_minute_is_speech`, `::test_SP3_ten_words_just_over_the_line_is_sparse`, `::test_SP3_the_rate_line_for_larger_counts`; `pipeline/tests/test_properties_sparse_speech.py::test_SP3_every_word_count_under_the_floor_is_no_speech_on_a_duration_grid`
Evidence: example tests plus the exhaustive grids listed under SP1.

### SP4. Empty Moments Fall Back to the Speech Path

If `N(w, d) ≠ None` and `music_moments(audio, SAMPLE_RATE) = ∅`:

- `w = 0` ⇒ the stage raises `StageError` (the pre-existing "No speech was found" error);
- `w > 0` ⇒ the stage returns the ordinary speech output, with `mode`, `mode_reason` and `words_per_minute` absent.

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP4_empty_moments_for_gameplay_continue_on_the_speech_path`, `::test_SP4_empty_moments_and_no_words_is_the_existing_stage_error`, `::test_SP4_empty_moments_with_a_few_words_stays_on_the_speech_path`
Evidence: example tests.

### SP5. Taken Output

If `N(w, d) = ρ ≠ None`, the fallback is `"music"` and `music_moments` returned a non-empty list `L`, the stage output satisfies:

- `out.mode = "music"` and `out.mode_reason = ρ`;
- `out.words_per_minute = round(r(w, d), 2)`;
- `out.music_moments = [{start, end, score} for (start, end, score) ∈ L]`;
- `out.word_count = w` and the keys `segments`, `word_count`, `music_moments` and `mode` are all present (no existing key is dropped).

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP5_taken_output_carries_reason_and_rate`, `::test_SP5_taken_output_keeps_the_existing_keys`
Evidence: example tests (rates 4.75, 16.29, 12.0, 0.0).

### SP6. Progress Message

When `L ≠ ∅` the stage emits one message with `mode = "music"`:

- `ρ = "sparse_speech"` ⇒ `"Too little dialogue (w words in d/60 min): choosing the |L| most intense moments of the audio instead."` with `d/60` formatted to one decimal;
- `ρ = "no_speech"` ⇒ `"No dialogue found: choosing the |L| most intense moments of the music instead."`;
- the two messages never both appear in one run.

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP6_sparse_speech_says_too_little_dialogue`, `::test_SP6_no_speech_keeps_the_existing_no_dialogue_message`
Evidence: example tests. Untested clause: the minutes figure `d/60` and the count `|L|` inside the sparse message are not asserted (only the substring "too little dialogue" and the word count are). The `|L|` clause is also unasserted for the no-speech message.

### SP7. Ordinary Speech and Default Jobs Unchanged

- A job whose fallback is not `"music"` (the default profile) never takes the music path for any `(w, d)`, including `(19, 240.0)`, `(6, 90.0)`; its output has no `mode` key.
- For `w ≥ M` and `r(w, d) ≥ S` the output has no `mode`, `mode_reason` or `words_per_minute`, its pre-existing keys are unchanged, and two runs on the same input give equal output.
- `w ≥ M ∧ r(w, d) ≥ S(1 + 10^-9) ⇒ N(w, d) = None`.

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP1_default_profile_never_takes_the_music_path`, `::test_SP5_ordinary_speech_output_has_no_mode_reason`, `::test_SP5_twelve_words_in_twenty_seconds_stays_on_the_speech_path`, `::test_SP7_existing_output_keys_are_unchanged`, `::test_SP7_normal_rate_output_is_repeatable`; `pipeline/tests/test_properties_sparse_speech.py::test_SP7_normal_rate_speech_is_never_diverted`
Evidence: example tests and a generated-input test, 200 examples, derandomized.

### SP8. Speech Rate

`speech_rate(w, d) = r(w, d)` as defined in SP1: `60 w / d` for `w > 0 ∧ Fin(d)`, else `0.0`. In particular `r(w, d) = 0.0` for `w ≤ 0`, `d = 0`, `d < 0`, and (by the docstring "the duration is not a positive number") for `d = ±∞` and `d = NaN`. Pinned: `r(30, 60) = 30`, `r(1, 3) = 20`, `r(45, 90) = 30`; `|r(w, d) - 60 w / d| ≤ 10^-12 · max(1, 60w/d)` on the grid `0 ≤ w ≤ 60`, `1 ≤ d ≤ 300`.

Checked by: `pipeline/tests/test_sparse_speech.py::test_SP3_speech_rate_is_zero_without_words_or_time`, `::test_SP3_speech_rate_is_words_per_minute`; `pipeline/tests/test_properties_sparse_speech.py::test_SP3_speech_rate_matches_sixty_w_over_d_on_the_grid`, `::test_SP2_speech_rate_is_monotone_the_same_way`
Evidence: example tests and an exhaustive grid. Untested clause: `r(w, NaN) = 0.0` (the zero-rate tests use `d = 0` and negatives only; `±∞` is covered only through `N`, which has its own `Fin` guard).

---

## No Long Freeze (`autoclip_profile.probe.plan_holds`, `longest_hold`, `held_seconds`) - Retired for Rendering

Retired for rendering (2026-12-17, superseded by NH1 to NH5 below): `Probe.cut_plan` no longer calls `plan_holds` and the renderer never holds frames for cut pacing. `plan_holds`, `longest_hold`, and `held_seconds` remain pure functions, and rules FZ1 to FZ13 (with `PICTURE`) are kept here for reference on those helpers.

Notation for this section. `X` is a finite list of cut times (reals, any order, duplicates allowed), `D > 0` the clip duration, `s = min_shot` (default `MIN_SHOT_S = 0.8`, `s > 0`), `m = max_per_10s` (default `MAX_CUTS_PER_10S = 10`, `m ≥ 1`), `H = HOLD_MAX_S = 1.0`, `τ = 0.1` (the tail margin written in the code), `δ = 10^-9` and `γ = 10^-6` (the two tolerances written in the code). `plan_holds(X, D, s, m) = (K, Q)` where `K = (k_1 < ... < k_n)` are the kept change-of-picture times and `Q = ((a_1, b_1), ..., (a_p, b_p))` the holds (last frame of the previous shot stays on screen on `[a_i, b_i)`). A hold that ends before `D` is a *release hold* and its end `b` the *release* `r`; the one hold that ends at `D`, if any, is the *final hold*.

The procedure, exactly as built. Let `X* = sort(X)` (ascending, duplicates kept). Start with `ℓ = 0` (last kept time), `q = 0` (quiet-until), `K = Q = ()`. For `c` in `X*` in order:

1. Skip `c` when `c ≤ ℓ + δ ∨ c ≥ D - δ ∨ c < q`.
2. Let `G(c) :⇔ c - ℓ ≥ s - δ`, `R(c) :⇔ |K| < m ∨ c ≥ K_{-m} + 10 - δ` (where `K_{-m}` is the m-th most recent kept time), `T(c) :⇔ D - c ≥ s + τ`.
3. If `G(c) ∧ R(c) ∧ T(c)`: append `c` to `K`, set `ℓ = c`.
4. Otherwise let `a = max(c, [¬G] (ℓ + s), [¬R] (K_{-m} + 10))` (terms with a false bracket are left out) and `ρ = min(a, c + H)`.
   - If `D - ρ < s + τ`: if `D - c > γ` append the final hold `(c, D)` to `Q`; then stop (all later cuts are dropped).
   - Else append `(c, ρ)` to `Q`, append `ρ` to `K`, set `ℓ = ρ` and `q = ρ + s`.

Comparisons with a tolerance: the three skip tests (`δ`), `G` (`δ`), `R` (`δ`), and the final-hold guard (`γ`). Comparisons with no tolerance (exact float comparison): `c < q`, `T(c)`, and `D - ρ < s + τ`.

Rule ids follow the round specification. FZ3 was reworded and replaced by FZ12; the id FZ3 is retired.

### FZ1. No Long Freeze

For every `(a, b) ∈ Q`: `0 ≤ a < b ≤ D`, and

- `b < D ⇒ b - a ≤ H` (up to float rounding of `(c + H) - c`; the tests allow `10^-9`);
- `b = D ⇒ γ < b - a < H + s + τ`, at most one hold has `b = D`, and it is the last element of `Q`.

Proof sketch. A release hold is `(c, ρ)` with `ρ ≤ c + H` by step 4, so `ρ - c ≤ H`; and `ρ < D` because the branch is only entered when `D - ρ ≥ s + τ > 0`. `ρ > c` there: `ρ = c` needs `G ∧ R` true, which makes `T` the failing test, and then `D - ρ = D - c < s + τ`, the final branch. A final hold is entered only when `D - ρ < s + τ` with `ρ ≤ c + H`, and `D - c ≤ (D - ρ) + (ρ - c)`, so `D - c < s + τ + H` (strict); the guard gives `D - c > γ`; the procedure stops, so it is last. Since consecutive holds are `≥ s` apart (FZ8), merged frozen stretches obey the same bound (see PICTURE).

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ1_hold_length_bound`, `::test_FZ5_single_early_cut_never_freezes_more_than_one_second`, `::test_FZ1_exhaustive_grid_default_like`, `::test_FZ1_FZ2_FZ12_FZ11_FZ8_exhaustive_grid_tight_rate`, `::test_FZ1_FZ2_FZ12_FZ8_exhaustive_grid_min_shot_longer_than_cap`; `pipeline/tests/test_no_long_freeze.py::test_FZ1_hold_max_s_constant_is_one_second`, `::test_FZ1_ten_cuts_0_3_seconds_apart`, `::test_FZ1_cut_0_4_seconds_before_the_end_holds_only_to_the_end`, `::test_FZ1_cut_0_4_seconds_before_the_end_after_a_kept_cut`, `::test_FZ1_short_tail_after_release_runs_the_hold_to_duration`, `::test_FZ1_final_hold_never_exceeds_cap_plus_min_shot_plus_tenth`
Evidence: generated-input tests, 150 examples, derandomized; exhaustive grids (cuts on a 0.1 s grid in a 3 s clip, up to 4 cuts with repeats, for `(s, m) ∈ {(0.75, 10), (0.35, 2)}`, up to 3 cuts for `s = 1.55`). Untested clauses: the strictness of the final bound (`<`, the tests allow `≤` plus `δ`) and the lower bound `b - a > γ` of a final hold (see FZ9).

### FZ2. Structure of the Plan

- (a) `∀ i: b_i + s ≤ a_{i+1}` (holds are ordered and disjoint; stronger: FZ8). The property tests assert only `b_i ≤ a_{i+1} + δ`.
- (b) `K` is strictly increasing and `∀ k ∈ K: 0 < k < D`.
- (c) `∀ k ∈ K, ∀ (a, b) ∈ Q: ¬(a + δ < k < b - δ)` (no kept time falls strictly inside a hold).
- (d) Tail room: `∀ k ∈ K: D - k ≥ s + τ - δ`. Proof: an accepted cut passes `T`; a release `ρ` is appended only after `D - ρ ≥ s + τ`.
- (e) Accounting: `∀ c ∈ X`, at least one of: `∃ k ∈ K: |c - k| ≤ 10^-6`; `∃ (a, b) ∈ Q: a - 10^-6 ≤ c < b + 10^-6`; `c ≤ 10^-6` or `c ≥ D - 10^-6`; `∃` release `r: r - 10^-6 ≤ c < r + s + 10^-6`. (Every cut is kept, held, or ignored for a stated reason.)

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ2_order_disjointness_and_ranges`, `::test_FZ2_tail_room_for_every_kept_time`, `::test_FZ2_accounting_every_cut_kept_or_held`, `::test_FZ2_exhaustive_grid_default_like`, `::test_FZ2_accounting_and_tail_exhaustive_grid_default_like`; `pipeline/tests/test_no_long_freeze.py::test_FZ2_ten_cuts_0_3_seconds_apart_picture_changes_keep_up`
Evidence: generated-input tests, 150 examples, derandomized; the exhaustive grids of FZ1.

### FZ4. Identity and Empty Input

- `X = ∅ ⇒ plan_holds(X, D, s, m) = ((), ())`.
- Let `X°` be `X*` with every `c ≤ δ` or `c ≥ D - δ` removed and with duplicates removed. If running steps 2 and 3 along `X°` (starting at `ℓ = 0`) accepts every cut, then `K = X°` and `Q = ()`. Conversely `Q = ()` iff every cut that is not skipped in step 1 is accepted.

Proof sketch: step 4 is the only place that appends to `Q` or sets `q`; while it is never entered `q = 0`, and `c < 0` is false for `c > δ`, so step 1 skips only the cuts the definition of `X°` removes (a duplicate has `c ≤ ℓ + δ`), and step 3 reproduces the sequence.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ4_no_cuts_gives_empty_result`, `::test_FZ4_identity_on_inputs_every_cut_of_which_was_allowed`, `::test_FZ4_identity_whenever_the_old_rule_allows_every_cut`, `::test_FZ4_exhaustive_grid_default_like`; `pipeline/tests/test_no_long_freeze.py::test_FZ4_no_cuts_gives_empty_result`, `::test_FZ4_well_spaced_cuts_are_all_kept_with_no_holds`, `::test_FZ4_well_spaced_cuts_default_config_longer_clip`, `::test_FZ4_cut_exactly_min_shot_after_previous_is_allowed`, `::test_FZ4_rate_limit_allows_exactly_max_minus_one_in_window_then_next`, `::test_FZ4_single_allowed_cut`
Evidence: generated-input tests, 150 examples, derandomized (the oracle is the old three-condition rule restated from the spec); exhaustive grid.

### FZ5. A Single Early Cut

For `X = {c}`, `c ∈ [0, 3]`, `D ∈ [1, 40]`, default `s` and `m`: `|Q| ≤ 1`, every hold in `Q` has length `≤ H` (or `< H + s + τ` when it ends at `D`), and `Σ (b - a) ≤ H + s + τ`.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ5_single_early_cut_never_freezes_more_than_one_second`; `pipeline/tests/test_no_long_freeze.py::test_FZ5_live_cut_at_half_second_in_16_5_second_clip`, `::test_FZ5_live_cut_at_half_second_exact_release_at_min_shot`, `::test_FZ5_live_cuts_3_and_3_5_in_12_second_clip`, `::test_FZ5_live_cuts_3_and_3_5_exact_release_at_min_shot`
Evidence: generated-input test, 150 examples, derandomized; example tests (a cut at 0.5 s in a 16.5 s clip gives `K = (0.8)` and `Q = ((0.5, 0.8))`, the live cases).

### FZ6. Totality and Order Independence

- For every `X`, `D`, `s > 0`, `m ≥ 1`, finite: `plan_holds` returns a pair of lists, each hold a pair, and does not raise.
- `∀ π permutation of X: plan_holds(π(X), D, s, m) = plan_holds(X, D, s, m)`.
- The defaults are `s = MIN_SHOT_S` and `m = MAX_CUTS_PER_10S`.
- A clip with `D < s + τ` gets `K = ()` (no accepted cut passes `T`, and no release passes `D - ρ ≥ s + τ`). The tiny-clip tests assert this only through the FZ1 and FZ2 checks, not as an exact `K = ()` equality.

Proof: `X` is only read through `sort(X)`, and the loop makes `|X|` iterations. Outside the domain (not catalogued, no test): `m ≤ 0` (`K_{-0}` is `K_0`, an `IndexError` on empty `K`), `s ≤ 0`, NaN cuts.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ6_total_never_raises_and_returns_lists`, `::test_FZ6_input_order_does_not_matter`; `pipeline/tests/test_no_long_freeze.py::test_FZ6_empty_list_does_not_raise`, `::test_FZ6_duplicate_cuts_do_not_raise_and_obey_invariants`, `::test_FZ6_unsorted_input_is_sorted_first`, `::test_FZ6_unsorted_burst_gives_same_result_as_sorted`, `::test_FZ6_unsorted_input_obeys_invariants`, `::test_FZ6_defaults_come_from_module_constants`, `::test_FZ6_tiny_clip_shorter_than_min_shot`, `::test_FZ6_min_shot_larger_than_clip`
Evidence: generated-input tests, 150 examples, derandomized.

### FZ7. Provenance

`∀ k ∈ K: (∃ c ∈ X: |k - c| ≤ 10^-6) ∨ (∃ (a, b) ∈ Q: |k - b| ≤ 10^-6)`. A kept time is a source cut or a release; the plan invents no other time. Proof: `K` is only appended `c` (step 3) or `ρ` (step 4, which is also the `b` of the hold appended with it).

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ7_provenance_kept_is_cut_or_release`, `::test_FZ2_accounting_and_tail_exhaustive_grid_default_like`
Evidence: generated-input test, 150 examples, derandomized; exhaustive grid.

### FZ8. Live Picture After Every Release

For every release `r = b_i` (`b_i < D`): every cut `c` with `c < q = r + s` is skipped, hence

- `a_{i+1} ≥ r + s` (no hold starts in `(r, r + s)`; the cuts inside the hold itself are also skipped since `r < q`);
- `∀ k ∈ K, k > r: k ≥ r + s` (no kept time in `(r, r + s)`).

The test `c < q` is an exact float comparison, with no tolerance. A cut exactly `s` after the release is not skipped: it faces `G`, which passes since `c - r = s`. Proof: kept times after a release are either a cut `c ≥ q` or a release `ρ ≥ c ≥ q`.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ8_live_picture_after_every_release`, `::test_FZ8_exhaustive_grid_default_like`, `::test_FZ1_FZ2_FZ12_FZ11_FZ8_exhaustive_grid_tight_rate`, `::test_FZ1_FZ2_FZ12_FZ8_exhaustive_grid_min_shot_longer_than_cap`; `pipeline/tests/test_no_long_freeze.py::test_FZ8_cut_just_after_release_is_ignored`, `::test_FZ8_cut_exactly_at_release_is_ignored`, `::test_FZ8_cut_one_second_in_does_not_start_a_second_hold`, `::test_FZ8_cut_a_full_min_shot_after_release_is_allowed_again`, `::test_FZ8_cut_just_inside_the_ignore_window_is_ignored`, `::test_FZ8_two_holds_are_separated_by_at_least_min_shot_of_live_picture`, `::test_FZ8_the_ignore_window_does_not_apply_after_an_allowed_cut`
Evidence: generated-input test, 150 examples, derandomized; exhaustive grids.

### FZ9. Cuts at the Clip Ends and Duplicates

For every `X`:

- `plan_holds(X ⊎ {c}) = plan_holds(X)` for every `c ≤ δ` (a cut at the clip start);
- `plan_holds(X ⊎ {D}) = plan_holds(X)` (a cut at the clip end; the code skips `c ≥ D - δ`);
- `plan_holds(X ⊎ X) = plan_holds(set(X))` (a duplicate cut time counts once).

Proof sketch for duplicates (`s > 0`): after `c` is accepted `ℓ = c`, so its copy has `c ≤ ℓ + δ`; after `c` starts a release hold `q = ρ + s > c`, so its copy has `c < q`; after a final hold the procedure has stopped. The clip-end cut is protected twice: by the skip `c ≥ D - δ`, and, if that skip is removed, by `T(c)` failing and the final-hold guard `D - c > γ` failing, which appends nothing and stops (this is why dropping either `δ` skip alone does not change any output).

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ9_cut_at_zero_is_ignored`, `::test_FZ9_cut_at_duration_is_ignored`, `::test_FZ9_duplicate_cut_times_count_once`; `pipeline/tests/test_no_long_freeze.py::test_FZ9_duplicate_of_an_allowed_cut_counts_once`, `::test_FZ9_many_duplicates_count_once`, `::test_FZ9_duplicates_give_the_same_result_as_the_single_cut`, `::test_FZ9_duplicate_of_a_rejected_cut_starts_one_hold`, `::test_FZ9_cut_at_zero_is_ignored`, `::test_FZ9_cut_at_zero_does_not_disturb_the_other_cuts`, `::test_FZ9_cut_within_a_nanosecond_of_zero_is_ignored`, `::test_FZ9_cut_at_duration_is_ignored`, `::test_FZ9_cut_at_duration_does_not_disturb_the_other_cuts`, `::test_FZ9_cut_within_a_nanosecond_of_duration_is_ignored`, `::test_FZ9_cuts_at_zero_and_duration_together`
Evidence: generated-input tests, 150 examples, derandomized. Untested clauses (built, found by the 2026-12-16 mutation run): (i) the boundary `c = ℓ + δ` exactly is skipped, e.g. `plan_holds([1e-9], 5.0) = ([], [])`; (ii) a cut `c` with `D - γ < c < D - δ` yields no hold and stops the plan, e.g. `plan_holds([4.9999995], 5.0) = ([], [])`, i.e. no final hold shorter than `γ`.

### FZ10. Tolerance on the Allowed Test

- Gap: `∀ ℓ ≥ 0, e ≥ 0`, with `c = ℓ + s` after float rounding and `R`, `T` true: `G(c)` holds. In particular two cuts `first = s + e` and `second = first + s` in a clip with `D ≥ second + s + τ + 1` are both kept and `Q = ()` for every `e ∈ [0, 20]` and `s ∈ {0.1, 0.3, 0.75, 0.8, 1.0, 1.5}`.
- Rate: `c ≥ K_{-m} + 10 - δ` suffices for `R(c)`: a cut `5 · 10^-10` before the ten-second mark is allowed.
- The tail tests `T(c)` and `D - ρ < s + τ` and the quiet test `c < q` have no tolerance.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ10_allowed_test_tolerates_float_noise`; `pipeline/tests/test_no_long_freeze.py::test_FZ10_release_at_3_8_after_kept_3_0_is_not_pushed_to_the_cap`, `::test_FZ10_cut_at_3_8_after_kept_3_0_is_allowed`
Evidence: generated-input test, 150 examples, derandomized. Untested clauses (built, found by the 2026-12-16 mutation run), each a one-line pin for a test author:

- rate tolerance: `plan_holds([1.0, 2.0, 11.0 - 5e-10], 30.0, max_per_10s=2) = ([1.0, 2.0, 10.9999999995], [])`; and the exact boundary `plan_holds([1.0, 2.0, 11.0 - 1e-9], 30.0, max_per_10s=2) = ([1.0, 2.0, 10.999999999], [])`;
- gap boundary: `plan_holds([0.8 - 1e-9], 5.0) = ([0.8 - 1e-9], [])`, a cut exactly `s - δ` after the clip start is allowed;
- tail boundary on a release: `plan_holds([0.2], 0.9, min_shot=0.4) = ([0.4], [(0.2, 0.4)])` (here `D - ρ = 0.9 - 0.4` equals `s + τ = 0.4 + 0.1` in floats, so the release is allowed and not turned into a final hold).

### FZ11. The Cap Beats the Rate Limit

When `¬R(c)` the earliest allowed time includes `K_{-m} + 10`, but the release is `ρ = min(a, c + H)`:

- `ρ - c ≤ H` always, so a rate-limited cut holds at most `H` even when `K_{-m} + 10 > c + H`; the plan then keeps `ρ = c + H` although it may put `m + 1` kept times inside `(ρ - 10, ρ]`;
- `∀ k ∈ K` that is not cap-forced (not `k = b ∧ b - a = H` for a hold `(a, b)`): `|K ∩ (k - 10 + δ, k]| ≤ m`;
- when the rate window ends within the cap (`K_{-m} + 10 ≤ c + H`) the release waits for it: `ρ ≥ K_{-m} + 10`.

Proof sketch for the middle clause: for an accepted cut `c` or a non-forced release `ρ`, either `|K| < m` before it (so at most `m` after), or `c ≥ K_{-m} + 10 - δ` (resp. `ρ ≥ K_{-m} + 10`), which puts `K_{-m}` and everything earlier outside the window and leaves only the `m - 1` later kept times plus the new one.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ11_rate_limit_for_non_forced_kept_times`, `::test_FZ1_FZ2_FZ12_FZ11_FZ8_exhaustive_grid_tight_rate`; `pipeline/tests/test_no_long_freeze.py::test_FZ11_burst_exceeding_cut_rate_is_capped_at_hold_max`, `::test_FZ11_release_waits_for_rate_window_when_that_is_within_the_cap`
Evidence: generated-input test, 150 examples, derandomized; exhaustive grid with `m = 2`.

### FZ12. Spacing of Kept Times

With `k_0 = 0`: `∀ i ≥ 1: k_i - k_{i-1} ≥ min(s, H) - δ`, and `k_i - k_{i-1} < s - δ ⇒ k_i` is cap-forced (the end of a hold of length `H`).

Proof sketch: an accepted cut has `G`, so the gap is `≥ s - δ`. A release `ρ` with `G(c)` true has `ρ ≥ c ≥ ℓ + s - δ`; with `¬G(c)`, `ρ = min(a, c + H) ≥ min(ℓ + s, ℓ + H)` since `c ≥ ℓ`, and `ρ < ℓ + s` only when `ρ = c + H` (cap-forced).

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_FZ12_spacing`, `::test_FZ12_exhaustive_grid_default_like`, `::test_FZ1_FZ2_FZ12_FZ11_FZ8_exhaustive_grid_tight_rate`, `::test_FZ1_FZ2_FZ12_FZ8_exhaustive_grid_min_shot_longer_than_cap`; `pipeline/tests/test_no_long_freeze.py::test_FZ12_burst_release_forced_by_cap_may_be_sooner_than_min_shot`, `::test_FZ12_first_kept_forced_by_cap_is_at_least_min_of_min_shot_and_cap`, `::test_FZ12_kept_gaps_for_default_config_burst`
Evidence: generated-input test, 150 examples, derandomized; exhaustive grids.

### PICTURE. Frozen Stretches

Let a frozen stretch be a maximal union of touching holds (`a_{i+1} - b_i ≤ δ`). Then every stretch obeys the FZ1 bound for a single hold, and between two consecutive stretches there is at least `s - δ` of live picture. Proof: by FZ8, `a_{i+1} - b_i ≥ s > δ` for a release hold, and a final hold is last, so no two holds touch and each stretch is a single hold.

Checked by: `pipeline/tests/test_properties_no_long_freeze.py::test_PICTURE_no_frozen_stretch_beyond_the_fz1_bound`, `::test_PICTURE_exhaustive_grid_default_like`, `::test_PICTURE_exhaustive_grid_tight_rate`, `::test_PICTURE_exhaustive_grid_min_shot_longer_than_cap`
Evidence: generated-input test, 150 examples, derandomized; exhaustive grids.

### FZ13. Hold Measures (`longest_hold`, `held_seconds`)

For a list `Q` of intervals: `longest_hold(Q) = max_{(a,b) ∈ Q} (b - a)` with `longest_hold(()) = 0.0`; `held_seconds(Q) = Σ_{(a,b) ∈ Q} (b - a)` with `held_seconds(()) = 0.0`. For `Q` produced by `plan_holds` on a clip of length `D` (holds disjoint and inside `[0, D]`): `longest_hold(Q) ≤ held_seconds(Q) ≤ min(D, |Q| · longest_hold(Q))` and `longest_hold(Q) ≤ H` unless the last hold is final (then `< H + s + τ`).

Checked by: `pipeline/tests/test_no_long_freeze.py::test_contract_longest_hold_and_held_seconds_empty`, `::test_contract_longest_hold_and_held_seconds_values`, `::test_contract_longest_hold_and_held_seconds_agree_with_plan`
Evidence: example tests only (empty list; `[(0.5, 1.0), (2.0, 2.75), (5.0, 5.25)]` gives `0.75` and `1.5`; agreement with the plan for `[0.5]` in 16.5 s). Untested clause: the inequalities `longest ≤ held ≤ min(D, |Q| · longest)` over generated plans; no property test.

---

## No Frozen Picture (`autoclip_profile.probe.Probe.cut_plan`)

Notation for this section. Let `p` be a `Probe` with decoded video (`p.frames ≠ None`), `[t_0, t_1)` a query window with frame slice indices `a_0 = round(t_0 · FPS)` and `b_0 = round(t_1 · FPS)`, and `seg = p.frames[a_0 : b_0]`. When `|seg| < 2` (or `p.frames = None`), `p.cut_plan(t_0, t_1) = None`. Otherwise (`|seg| ≥ 2`), let `D = |seg| / FPS > 0`, `M_f = FLASH_MAX_FRAMES = 2`, `FPS = 25`, `δ = 10^-9`, `F = find_flashes(seg) = ((f_1, len_1), ..., (f_k, len_k))` with `f_i ∈ {0, ..., |seg| - 2}` and `len_i ∈ {1, ..., M_f}`, `X_src = true_cut_times(seg, F)`, and `P = p.cut_plan(t_0, t_1)`. Let `I_F = [(f / FPS, (f + len) / FPS) : (f, len) ∈ F]` be the raw flash intervals on `[t_0, t_1)` (measured in seconds from the slice start).

### NH1. Drop Equals Merged Flash Intervals Only

For every `p` with `p.frames ≠ None` and every window `[t_0, t_1)` with `|seg| ≥ 2`:

- `P["drop"] = merge_intervals([(f / FPS, (f + len) / FPS) : (f, len) ∈ F])`
- `⋃_{(a, b) ∈ P["drop"]} [a, b) = ⋃_{(f, len) ∈ F} [f / FPS, (f + len) / FPS)`

Ensures the renderer removes only detected flash frames and never inserts frame-hold intervals for cut pacing.

### NH2. Zero Holds and All Source Cuts Kept

For every `p` with `p.frames ≠ None` and every window `[t_0, t_1)` with `|seg| ≥ 2`:

- `P["held_s"] = 0.0`
- `P["longest_hold_s"] = 0.0`
- `P["kept_cuts"] = P["source_cuts"] = |X_src|`

Guarantees zero frozen-picture hold duration is planned or reported and every real source cut plays through.

### NH3. Dropped Interval and Total Drop Bounds

For every `p` with `p.frames ≠ None` and every window `[t_0, t_1)` with `|seg| ≥ 2` (with `M_f / FPS = 2 / 25 = 0.08` s):

- `∀ (a, b) ∈ P["drop"]: 0 < b - a ≤ M_f / FPS + δ`
- `Σ_{(a, b) ∈ P["drop"]} (b - a) ≤ |F| · (M_f / FPS) = 0.08 · |F|`

Proof sketch. Each flash `(f, len) ∈ F` satisfies `1 ≤ len ≤ M_f`, so its interval `[f / FPS, (f + len) / FPS)` has length `len / FPS ≤ M_f / FPS = 0.08`. Because `merge_intervals` preserves the union of intervals and outputs pairwise disjoint intervals, `Σ_{(a, b) ∈ P["drop"]} (b - a)` equals the total measure of `⋃_{(f, len) ∈ F} [f / FPS, (f + len) / FPS)`, which by subadditivity is at most `Σ_{(f, len) ∈ F} (len / FPS) ≤ |F| · (M_f / FPS)`. Whenever flashes are separated by at least one stable frame (`f_i + len_i < f_{i+1}`), `(f_i + len_i) / FPS + δ < f_{i+1} / FPS` (since `1 / FPS = 0.04 > 10^-9`), so `merge_intervals` leaves each flash interval unmerged with `b - a ≤ M_f / FPS + δ`. (Note on synthetic strobing inputs: `find_flashes` can emit abutting flashes `f_{i+1} = f_i + len_i` on alternating patterns such as `[0, 200, 0, 200, 0]`, where `merge_intervals` joins adjacent flash spans while still satisfying the total-drop bound `Σ (b - a) ≤ |F| · (M_f / FPS)`.)

Amended (NH3b, 2026-12-17): `P["drop"]` keeps only merged flash intervals `(a, b) ∈ merge_intervals(I_F)` with `b - a ≤ M_f / FPS + δ`, leaving longer back-to-back flash runs undropped (amending NH1) so no freeze is created while `P["flashes"] = |F|` is unchanged.

### NH4. Flash-Free Windows Drop Nothing

For every `p` with `p.frames ≠ None` and every window `[t_0, t_1)` with `|seg| ≥ 2`:

- `F = ∅ ⇒ P["drop"] = []` (for every cut list `X_src`, including `|X_src| ≥ 10` spaced `0.3` s apart).

Proof. `F = ∅` gives `I_F = []`, and `merge_intervals([]) = []`, independent of `X_src`.

### NH5. Remaining Cut-Plan Fields Unchanged

For every `p` with `p.frames ≠ None` and every window `[t_0, t_1)` with `|seg| ≥ 2`:

- `P["flashes"] = |F|`
- `P["source_cuts"] = |X_src|`
- `P["source_cuts_per_10s"] = round((|X_src| / D) · 10, 2)`
- `Probe.cut_plan` does not invoke `plan_holds` (`plan_holds` remains available as a pure function).

Preserves flash counts and source-cut rate diagnostics identically for the same decoded window frames.


---

## Music-Video Campaign Editing & Beat-Locked Visuals (TS1-TS14)

Let `O` be an `AutoclipOptions` instance with `O.music_video = True`, `A` be the source audio track with detected beat timestamps `B`, and `V` be the source video stream with native frame rate `f_src` and frame dimensions `(W_src, H_src)`.

- **TS1 Forced music-video mode.** When `O.music_video = True`, the ASR stage sets `mode = "music"` and selects beat-aligned windows via `music_moments(...)` regardless of sung or rapped vocal word count, so music videos are never misrouted into dialogue scoring.
- **TS2 Song-Artist label disambiguation.** Given a title in either `"Song - Artist"` or `"Artist - Song"` form plus optional `track_artist` / `track_song` hints and brief cues, `music.mode.track_label` resolves `(artist, song)` without swapping artist and song.
- **TS3 Focus-segment and beat-aligned windowing.** When `O.focus_start_s` or `O.focus_end_s` lies within the source duration `D`, `music_moments` restricts candidate windows to `[focus_start_s, focus_end_s]`; when `O.beat_cut = True` and `B` is non-empty, clip boundaries snap to detected beats in `B`.
- **TS4 Positive-only artist hooks.** When `O.positive_only = True`, every emitted hook satisfies `not music.hooks.is_negative(hook)` and centers on the named artist (`O.hook_must_contain` when set).
- **TS5 Native frame-rate preservation.** When `O.preserve_source_fps = True` or `O.music_video = True`, `renderer.resolve_output_fps(f_src, traj_fps, max_fps=M, preserve_source_fps=True)` returns `min(f_src, M)` rather than pulling `24 fps` film footage up to `30 fps`.
- **TS6 Exact required title unmasked vs MW-masked lyrics.** Required titles listed in `O.keep_exact` or `unit["keep_exact_extra"]` remain unmasked in hooks, track cards, captions, and required comments, while animated lyric captions in music mode pass `lyric_keep_exact = ()` so mild words inside lyric captions are masked according to the MW rules.
- **TS7 Verified synced lyric captions and beat-timed text fallback.** In music-video mode, Whisper runs with `vad_filter = False` and filters output through `music.lyrics.filter_reliable_lyric_words` (rejecting low-confidence segments, bracketed tags, and boilerplate hallucinations; never inventing lyrics). Verified words render in the house caption look (`speech_captions.HOUSE`). Any post-hook gap `>= 2.8 s` without reliable lyrics is filled with beat-timed non-lyric house-look cues (`music.lyrics.build_beat_text_words`) separated by `>= 0.70 s` from adjacent lyrics so lyric and beat cues never merge.
- **TS8 Full-bleed 9:16 music layout.** When `O.music_video = True` or `music_beat_plan` is enabled, the clip renders full-bleed `1080x1920` (`layouts.FULL`) with zero blurred letterbox bars, and the opening hook sits in the upper safe band (`center_y <= 620`) clear of lower-third lyric captions.
- **TS9 Continuous unbroken audio with beat-locked visual pacing.** When `music_beat_plan` is enabled, audio is trimmed once from `[clip_start, clip_end]` with zero skips or splices and normalized to target LUFS, while visual cuts, beat punch-in zooms (`1.12x`), and subtle downbeat flashes (`0.085 s` brightness pop) land strictly on detected musical beats with maximum static visual hold `<= 2.40 s`.
- **TS10 Bright shot selection and cinema shadow lift.** Visual spans whose native source frames are nearly black (`mean_luma < 19.5`, `min_luma < 15.0`, or `dark_frac > 0.84`) are replaced on the beat with distinct, non-repeating bright shots from the same source video (`no_foreign_footage = True` strictly preserved). Moody lit shots (`mean_luma < 38.0`) receive subtle shadow lift (`gamma = 1.20, brightness = 0.03`).
- **TS11 Strongest clear-face opening frame.** Visual span 0 (`t = 0.0 s`) selects a sharp, lit, temporally persistent high-confidence face shot (`score >= 0.78`, realistic face geometry, detected across `>= 2` opening sampled frames) whenever one exists in the source video, never opening on a blurred limb, black frame, or faceless flash.
- **TS12 Whole-face-safe framing and scene-cut snapping.** Every visual sub-shot splits at scene cuts (`cut_diff >= 15.0`) and horizontal face jumps (`|delta cx| >= 0.11`). For each sub-shot, `compute_face_safe_crop` centers on the largest foreground face with `0.35 * fw` lateral containment margin so faces are never sliced in half at crop edges, falling back to foreground action/saliency center only when faceless.
- **TS13 Zero foreign footage.** Every visual sub-span in `music_beat_plan` trims exclusively from `media_path` (the campaign source footage), never pulling external or stock media.
- **TS14 A replacement shot is a visible cut.** For a dark stretch that is replaced (not the opening), let `p` be the shot of the span before it and `v(w)` the score of a candidate window `w`. The chosen `w` maximises `v(w) * (0.35 if shot(w) = p else 1)`, so another bright shot is taken whenever its score is more than 0.35 times the best one from the shot already on screen, and small decoding differences between systems cannot leave one shot on screen for several cuts.

---

## How to Change a Rule

A failing property is never weakened to make the test suite pass. Every failure is triaged and ruled either a **product fault** or a **catalogue fault**:

1. **Product fault:** the rule in this document stands unchanged, and the implementation is fixed until the property holds.
2. **Catalogue fault:** the rule is updated here in mathematical form, the matching property test is updated to enforce the new statement, and a one-line `Amended (YYYY-MM-DD):` note is added to the entry recording the original wording and the reason for the change.
