# Freeze notes for the test author

For the freeze commit of 2026-12-24 on branch `house-style`. The rules are HS1 to HS14 in `docs/INVARIANTS.md`; where this file and the rules differ, the rules win. This file says what the outside of the engine expects, not how it is built.

## 1. What the fake model must answer

The engine asks the model for JSON: it hands over a prompt, a JSON schema and sometimes pictures. Tell the calls apart by the top-level fields of the schema.

| Call | Schema has | When | Pictures |
|---|---|---|---|
| Plan | `sendability` (one clip) or `clips` (several) | before the cut, as before | only for clips without speech and finished edits |
| Writer | `quotes` and the five angles | after the final cut, once or twice per clip | only for clips without speech and finished edits, second round |
| Check | `person` and `lines` | after each writer answer that has at least one usable line | 12 frames, for clips without speech and finished edits |

For one clip the order is writer, check, and if nothing strong came, writer, check again. That is at most four calls. For a clip that is written from its frames the first five lines come with the plan (field `hook_variants`), so there the order is plan, check, writer, check.

With `info_card` true, or `hook_overlay` false, there is no writer and no check call.

### Writer

Every field is required. The five angles are `curiosity_gap`, `bold_claim`, `relatable_pain`, `pattern_interrupt`, `visual_shock`.

| Field | Type | Meaning |
|---|---|---|
| each angle | object | one line |
| `text` in it | string | 3 to 12 words, then none, one or two emoji |
| `who` in it | string | the words of `text` that say who it is about, copied from `text` |
| `basis` in it | string | at least 3 words copied in one piece from the finished cut. For a clip written from its frames: what the frames show, not empty |
| `quotes` | list of strings | none to three whole sentences of the finished cut, 3 to 12 words each, copied exactly |

An angle as a bare text (the old form) is no line. That is the most common cause of `headline_none` in the old tests.

Valid example, for a clip in which somebody says "I moved here with two suitcases. My landlord only takes rent in live chickens. So I started a farm.":

```json
{
  "curiosity_gap": {"text": "Tenant pays the rent in live chickens 🐔", "who": "Tenant", "basis": "only takes rent in live chickens"},
  "bold_claim": {"text": "Landlord refuses cash and wants live chickens", "who": "Landlord", "basis": "only takes rent in live chickens"},
  "relatable_pain": {"text": "Tenant starts a farm just to pay rent", "who": "Tenant", "basis": "So I started a farm"},
  "pattern_interrupt": {"text": "Tenant moves in with suitcases and ends up farming", "who": "Tenant", "basis": "moved here with two suitcases"},
  "visual_shock": {"text": "Man raises chickens for his landlord", "who": "Man", "basis": "So I started a farm"},
  "quotes": [
    "My landlord only takes rent in live chickens."
  ]
}
```

### Check, clip with speech

`lines` holds one entry per line that was asked about, in any order. The prompt numbers them from 0 as `[0]`, `[1]` and so on: first the lines of the angles that passed the checks of the code, then the quotes. So the count can be smaller than five plus the quotes: count the numbers in the prompt.

| Field | Type | Meaning |
|---|---|---|
| `person` | string | name of the known person the clip is about, copied from the source title, the channel or the campaign, or `""` |
| `about` | list of strings | optional; only when the schema has it. At most two of the values that the schema lists |
| `lines[].index` | integer | number of the line, from 0 |
| `lines[].claim` | string | who does what |
| `lines[].proof` | list of strings | exact words of the clip that prove it. At least one with 3 or more words from the finished cut |
| `lines[].key` | string | the one quote of `proof` that carries the boldest part; 3 or more words from the finished cut |
| `lines[].against` | list of strings | words that contradict it; must be `[]` for a line to be shown |
| `lines[].misheard` | string | `""` for a line to be shown |
| `lines[].named` | string | name of a person that the line uses, or `""` |
| `lines[].named_right` | boolean | true when that person is the one who does it, and when `named` is `""` |
| `lines[].verdict` | string | `true`, `bent` or `false`, as a text, not as a boolean |
| `lines[].clear`, `complete`, `odd` | boolean | the first two must be true for a line to be shown |
| `lines[].pull` | number | 0 to 10; under 4 is not shown |

New since the last round: `person`, `key`, `named`, `named_right`. An entry without `key`, `named` or `named_right`, or with a wrong type, is no answer: the line gets `not_checked` and is not shown. A missing `person` counts as empty.

Valid example, for the first line of the writer example:

```json
{
  "person": "",
  "lines": [
    {
      "index": 0,
      "claim": "A tenant pays the rent with live chickens.",
      "proof": [
        "My landlord only takes rent in live chickens"
      ],
      "key": "My landlord only takes rent in live chickens",
      "against": [],
      "misheard": "",
      "named": "",
      "named_right": true,
      "verdict": "true",
      "clear": true,
      "complete": true,
      "odd": true,
      "pull": 8
    }
  ]
}
```

A fake that wants every clip accepted can give this answer for every number in the prompt, with `proof` and `key` taken from a stated sentence of the clip. The quote must not be a question, a guess or a hope (`only_asked`), and the first line must have `odd` true or `pull` of at least 6, or a second round follows.

Two traps with made-up transcripts:

- Clips that share one transcript and get the same line: the second is refused as `duplicate_hook`. Give every clip its own line.
- Two candidates that share more than 5.0 s of footage: only one stays (`duplicate_moment`), the one with the higher (`odd`, `pull`); of equals the one that was accepted first.

### Check, clip written from its frames

As above, plus:

| Field | Type | Meaning |
|---|---|---|
| `frames` | list of strings | one short text per frame, in order |
| `lines[].shown_in` | list of integers | numbers of the frames that show it, counted from 1. Needed when there is no spoken proof |
| `lines[].wrong_in` | list of integers | must be `[]` for a line to be shown |
| `lines[].never_seen` | string | must be `""` for a line to be shown |

Without speech `proof` is `[]` and `key` is `""`. Valid example (four frames shown here to keep it short, the engine sends 12):

```json
{
  "person": "",
  "frames": [
    "dirt track, a rider on a bike",
    "ramp, the rider in the air",
    "the rider lands on a hay bale",
    "the rider waves"
  ],
  "lines": [
    {
      "index": 0,
      "claim": "A rider lands on a hay bale.",
      "proof": [],
      "key": "",
      "against": [],
      "misheard": "",
      "named": "",
      "named_right": true,
      "shown_in": [
        2,
        3
      ],
      "wrong_in": [],
      "never_seen": "",
      "verdict": "true",
      "clear": true,
      "complete": true,
      "odd": true,
      "pull": 7
    }
  ]
}
```

### Plan

The plan answer keeps its old fields. New is only this: for a clip that is written from its frames it also holds `hook_variants` = an object with the five angles, each in the form {`text`, `who`, `basis`}, without `quotes`. For a clip with speech the plan is no longer asked for a headline or a card, and what it says about them is not used.

### Campaign options

A clip with a non-empty `brief_text` counts as paid unless `paid_campaign` is false. Then the options must hold:

```json
{
  "paid_campaign": true,
  "product_names": [
    "Can We Cook"
  ],
  "wording_must": [],
  "wording_never": []
}
```

`product_names` needs at least one name. `[]` for the other two says "there are none"; leaving them out says "not filled". Not filled: a clip with speech can only show a quote, and a music job stops before its first clip with `headline_campaign_rules`.

### New option and new records

- Option `source_channel`: text, default `""`. When it is empty the channel name of a downloaded source is used. It changes the fingerprint of the options, so a plan saved before this commit is made anew.
- Record of a clip: `headline` also holds `key`, `named` and `odd`; `headline_person` = the known person or `""`; `loudness` = {`lufs`, `true_peak_db`, `raised_db`, `ok`}.
- New refusals of a line: `only_asked`, `wrong_name`, `name_not_known`, `comparison_not_in_clip`.

## 2. Old tests that stop for one of these two reasons

Run on the code of this freeze (commit a17ccbc; only this file was added after it), without any change to a test. The full suite in parts: 896 failed, 1764 passed, 52 skipped. A second run, file by file, gave the cause of each failure: 897, one more because of a test that depends on the order (below).

- `headline_none`: 590 tests. In nearly all of them the fake answers with a bare text, has no check answer, or has one without the new fields. Remedy: the answers of section 1.
- `headline_campaign_rules`: 52 tests, in `test_music_track_card` and `test_viral_round1`. A campaign text is given, the wording options are not. Remedy: the campaign options of section 1.
- Neither: 255 tests, with the reason in the last column.

The table shows the first obstacle only. Behind it a test may still meet an old rule of section 3. Against the commit before (45adeb5) three failures are new, all three about the old 50 percent rule; no failure went away.

| File | `headline_none` | `headline_campaign_rules` | Other | Reason of the others |
|---|---|---|---|---|
| `test_action_text_from_frames` | 2 | 0 | 0 |  |
| `test_caption_retention_qc` | 0 | 0 | 2 | badges off (HS1), old effect file gone (HS6) |
| `test_card_after_hook` | 9 | 0 | 11 | info card (HS1), headline to the last frame (HS2) |
| `test_card_planning_shapes` | 135 | 0 | 26 | info card and its effect on layers (HS1, HS2) |
| `test_card_review_rules` | 53 | 0 | 160 | info card: nothing is asked or judged (HS1) |
| `test_card_says_only_the_clip` | 2 | 0 | 36 | info card (HS1) |
| `test_cluster` | 0 | 0 | 4 | see section 4 (HS12) |
| `test_crop_ease_joins` | 28 | 0 | 0 |  |
| `test_director_union_lock` | 0 | 0 | 4 | still camera (HS3), zoom (HS5), fixed cache version |
| `test_finished_edit` | 2 | 0 | 0 |  |
| `test_hook_reanchor` | 3 | 0 | 0 |  |
| `test_length_fit_start_quality` | 37 | 0 | 0 |  |
| `test_mid_wordless` | 11 | 0 | 0 |  |
| `test_music_track_card` | 0 | 8 | 2 | artist and song label (HS1) |
| `test_mutation_gaps` | 44 | 0 | 3 | old 50 percent rule (2, HS2); 1 depends on the order of the tests, see below |
| `test_mutation_gaps2` | 8 | 0 | 0 |  |
| `test_muted_rewrite_echo` | 36 | 0 | 0 |  |
| `test_opening_quality` | 9 | 0 | 0 |  |
| `test_properties_gate` | 6 | 0 | 0 |  |
| `test_properties_text_dup` | 3 | 0 | 1 | old 50 percent rule (HS2) |
| `test_rejection_records` | 15 | 0 | 0 |  |
| `test_render` | 0 | 0 | 1 | the ffmpeg first in the PATH of this run has no `subtitles` filter |
| `test_render_quality_and_storyline` | 0 | 0 | 3 | the test reads the last ffmpeg command; it now finds a second one without a filter for the picture. Probably the loudness and peak step (HS6); not traced |
| `test_storyline_edits_record` | 22 | 0 | 0 |  |
| `test_tighten_fourth_pass` | 16 | 0 | 0 |  |
| `test_tighten_long_words` | 4 | 0 | 0 |  |
| `test_tighten_opening` | 8 | 0 | 0 |  |
| `test_tighten_partial` | 3 | 0 | 0 |  |
| `test_tighten_stage` | 14 | 0 | 0 |  |
| `test_tighten_third_pass` | 3 | 0 | 0 |  |
| `test_two_layer_floor` | 3 | 0 | 0 |  |
| `test_two_layer_floor_keep` | 6 | 0 | 0 |  |
| `test_viral_round1` | 0 | 44 | 1 | info card or label text (HS1) |
| `test_vyra_1to1_and_burned_captions` | 0 | 0 | 1 | place of the headline (HS9) |
| `test_wordless_gate` | 12 | 0 | 0 |  |
| `test_wordless_gate_extend` | 38 | 0 | 0 |  |
| `test_wordless_gate_extend_neighbours` | 21 | 0 | 0 |  |
| `test_wordless_gate_extend_window` | 15 | 0 | 0 |  |
| `test_wordless_gate_payoff` | 22 | 0 | 0 |  |

The test that depends on the order is `test_rank2_4_stage_clips_without_hook_overlay_both_kept` in `test_mutation_gaps`: alone it fails with `originality_gate`, also on 45adeb5; in the full run it passes. With the headline off, effects are the only layer such a clip has, and they count only if the effect files can be decoded. The likely cause is a stand-in for ffmpeg in the test; this was not proven, since the builder does not read tests.

## 3. Old rules that no longer hold

`docs/house-style-old-tests.md` and `.tsv` list the old tests one by one, measured on an earlier commit (6379ea4). The groups there still explain the causes; the counts are of that commit.

| Old rule | Now | Rule |
|---|---|---|
| Every clip gets an info card; CARD1 to CARD16 judge it | No card, and no model call for one. CARD1 to CARD16 hold only with `info_card` true | HS1 |
| Artist and song label on a music clip | No label. The names may stand in the headline; text that a campaign requires stays | HS1 |
| Word callouts and badges are on | Off by default | HS1 |
| Opening hook of a few seconds | One headline from the first to the very last frame | HS2 |
| Hook as a bare text, planned before the cut, chosen by rotation | {`text`, `who`, `basis`}, written after the cut, checked by a second call, the best one shown, no rotation | HS2 |
| Muted pass: a second call rewrites the hook for viewers without sound | None. `clear` is part of the check | HS2 |
| All candidates get their texts, then the best are kept | One candidate at a time in the order of the score, until `max_clips` are accepted; the rest is `over_max_clips` | HS2 |
| Two clips are the same moment when they share more than half of the shorter one; the higher score stays | At most 5.0 s of shared footage; the better headline stays | HS2, Shared footage |
| A moment that is already in an accepted clip costs no model call | It gets its headline, because the headlines decide which clip stays | HS2, Shared footage |
| A missing card can leave a clip with too few layers | Headline, effects, large picture and narration count as layers | HS2, Layers of ours |
| Camera follows a walking person, moves are eased, joins slide | The camera stands still inside a shot; a change is a cut | HS3, HS4, HS10 |
| Zoom steps at many events, stronger | At most one in 8 s, at most 1.14 times | HS5 |
| Effects come with callouts; old effect files (`pop_callout.wav`, `riser_hit`) | Effects come from events on screen; new licensed set | HS6 |
| Loudness set in one pass, only the peak is checked afterwards | The finished file is measured: within 1 LU of the target, peak at most -1.0 dBTP, with the exception stated there | HS6 |
| Headline at a fixed height (centre at y = 320, or 0.15 to 0.35 of the height) | Clear of faces for the whole clip, in one of two layouts | HS9 |
| Minimum number of pictures, small cut-outs | No minimum; only flags and photographs, large | HS7, HS11 |
| One caption line per spoken word; it ends with its word (0.04 to 0.05 s) | One or two words per caption; it may stay up to 0.25 s longer | HS12 |
| A flag or photograph stays its 2.0 s whatever is said meanwhile | It is gone 0.1 s before another place (flag) or thing (photograph) is spoken or captioned; with less than 1.0 s left it is not shown and the next named one is tried. Added after the test runs of section 2, which were not repeated | HS14 |
| Progress line; fade at the loop | No progress line; a fade only without faces, else a hard cut | HS13 |
| Records equal byte for byte to the ones before | New fields as named above | HS2, HS6 |
| Fixed cache version of the camera stage | It changes with the camera; a test should not pin the number | HS3 |

Four old test files work on the old "more than half" rule and need new cases for the 5.0 s: `test_viral_round1`, `test_properties_text_dup`, `test_mutation_gaps2`, `test_card_review_rules`.

## 4. test_cluster.py

It expects `build_turns` (3 tests) and `cluster_windows` (1 test) in the module `diarize.cluster`. The module has neither; they were taken out when speakers began to be told apart by the voices of whole pieces of speech (HS12, "Who speaks"). What stands in their place:

| Old | New |
|---|---|
| `cluster_windows(embeddings, num_speakers)`: a speaker for every window | `pieces_of(segments)`: list of (start, end) of everything said in one go, then `voices(pieces, windows, embeddings)`: the number of the speaker of every piece, 0 for the one who is heard first |
| `build_turns(windows, labels)` | `turns_of(pieces, labels)`: list of {`speaker`, `start`, `end`} |
| `assign_words(segments, turns)` | unchanged |

The rule to test is in HS12: a cut at the end of a sentence and at a pause, close voices form one speaker, a voice that is heard for less than 6 s in the whole source is no speaker of its own.

## 5. Known limits, not part of this freeze

- Text that is burned into the source can be cut at the edges of the picture.
- A name that the transcript heard wrong can stand in a caption.
- No effects on events in a game: nothing recognises them.
- The manual editor was not worked on in this round.
