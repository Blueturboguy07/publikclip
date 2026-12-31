# The 753 old tests that fail under the house style

Full list, one line per test: `house-style-old-tests.tsv` (group, rule, cause, test, first message, two cross checks, advice).

How it was measured, all on the same machine and with the same Python and ffmpeg:

- Live engine `54f43bc`: 2708 passed, 0 failed. So none of the 753 comes from the machine.
- House style, default options: 739 failed, 14 errors in the set-up of a test, 753 together.
- House style with `info_card=True` (old card, old opening hook, headline as a bare text): 23 of the 753 still fail, 730 pass.
- House style with old-form answers accepted (a test aid outside the repository, earlier revision of the branch): shows which tests fail only through the form of the model answer.

The first two house style runs were made before the last change of 6379ea4 (nine more emoji pictures and the matching text rule in `headline.py`). The full suite was then run once more on 6379ea4 itself (2026-12-24): 739 failed and 14 errors, the same 753 names. The list says nothing about the code after 6379ea4.

| Group | Count | Rule | Cause | Example |
|---|---|---|---|---|
| A | 315 | HS2 | The stand-in model answers with a bare text. A headline now needs who and basis, so it is refused: 277 say `headline_none`, 38 find another result later on | `test_action_text_from_frames.py::test_a_clip_that_shows_nothing_is_refused` |
| B | 49 | HS2 | Same bare texts, then the fallback quote. All clips of the test share one made-up transcript, so they get the same quote, and the second is refused as `duplicate_hook` | `test_card_review_rules.py::test_CARD14_a_broken_storyline_proposal_is_dropped_and_the_others_stay[empty]` |
| C | 66 | HS2 | A campaign text is given but its product names are not filled in: every candidate is refused, `headline_campaign_rules` | `test_music_track_card.py::test_adding_a_label_adds_only_the_track_card_layer` |
| R | 35 | HS2 | The muted rewrite comes as a bare text | `test_mutation_gaps.py::test_rank1_1_space_separated_terminal_punctuation_stage` |
| D | 34 | HS2 | Headline and effects count as layers, so a clip is no longer refused for a missing card. This includes tests that use a refused card to remove a neighbour | `test_card_planning_shapes.py::test_card_refused_for_its_wording[one_moment_no_hook-adds_nothing]` |
| E | 228 | HS1 | No info card is asked for, checked, drawn or recorded | `test_card_after_hook.py::test_CARD2_card_is_recorded_if_and_only_if_drawn` |
| L | 3 | HS1 | Artist and song label of a music clip is not shown | `test_music_track_card.py::test_track_card_stays_when_the_hook_overlay_is_off` |
| K | 1 | HS1 | Defaults: word callouts and badges are off | `test_caption_retention_qc.py::test_options_defaults_and_high_contrast_pools` |
| K | 2 | HS1, HS2 | Records compared byte for byte with the old look, new fields differ | `test_rejection_records.py::test_rule3_kept_extended_and_regular_units_byte_identical_to_today` |
| K | 6 | HS2 | The headline stays to the very last frame, its end is written 0.2 s past the end | `test_card_after_hook.py::test_CARD1_overlapping_card_follows_the_hook` |
| K | 2 | HS3 | Camera does not follow a walking person inside a shot (1), and the fixed cache version of the camera step (1) | `test_director_union_lock.py::test_expected_one_track_walking_not_locked` |
| K | 2 | HS5 | Strength and trigger of the zoom | `test_director_union_lock.py::test_control_punch_in_event_narrows_crop_and_tracks_centre_y` |
| K | 2 | HS6 | Old effect file gone (1), effects planned from events and not from callouts (1) | `test_caption_retention_qc.py::test_retention_callouts_progress_bar_sfx_and_offline_broll` |
| K | 3 | HS9 | Place of the headline | `test_viral_round1.py::test_r4_headline_sits_in_the_top_third_and_spans_most_of_the_width[label]` |
| K | 5 | HS12 | A caption may stay up to 0.25 s longer (3), one line per one or two words and not per spoken word (2) | `test_tighten_render.py::test_tightened_render_captions_match_remapped_words_and_do_not_split_at_cut` |

Sum 753. Group K is the 23 that also fail with `info_card=True`. Many tests have more than one cause: the group is the first one met. Column "passes when old-form answers are accepted" = no means that the form of the answer alone is not the whole reason; the card or the layer rule follows.

No failure without a rule was found. What is lost for the default look until the tests are replaced: a broken model answer costs only its own clip (CARD14), longer ends and neighbours (`wordless_gate_extend`), the rejection records, and the lower limit of two layers. Most tests of these mechanics now stop at an earlier step, so they no longer check them.
