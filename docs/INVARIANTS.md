# Invariants

Rules that must hold for every clip. Tests are written from this file.

## Context card and opening hook

The hook is shown on [hs, he), the card is planned on [cs, ce), the clip is T long. All times are output seconds.
"Not stacked" means `allow_stacked_cards` is false, which is the default.

- **CARD1** Not stacked, hook and card both valid and overlapping: the card is drawn right after the hook. It starts at
  cs' = he, keeps its length ce - cs, and ends at min(cs' + length, T). It is drawn only if at least 2.0 s are left.
- **CARD2** A clip records a "card" layer, and counts it in `layer_types` and in the originality check, if and only if
  that card is really drawn. The recorded times are the drawn times. A card planned past the end of the clip is cut to T. A clip left with no layer that counts is refused
  exactly as a clip without a card is. This includes a clip without speech whose texts were written from its frames
  (`text_from_frames`), at planning and at rendering. Recorded times never exceed T.
  A card whose end is not after its start (a clip of 0.75 s or less) is never drawn, so it does not count.
- **CARD3** A card that does not overlap the hook keeps its times. A clip without a hook keeps its card as it is.
- **CARD4** Hook and card are never on screen at the same time unless `allow_stacked_cards` is true. With it true
  nothing changes.
- **CARD5** The music track card (`track_card`) is not touched by any of this.

Where it is decided: `autoclip_profile/cards.py` `place_card`, and nowhere else. Planning (`stage.py` `_layers`) calls it
before the originality check. Rendering (`render.py` `drawn_card`) calls the same function on the plan, where a card that
is already placed keeps its times, and `cards.with_card` puts the answer into the record. So a plan made before this rule,
or a card the renderer cannot draw, is also recorded as it is on screen.

Follow-up, not built: every card should be placed off the speaker's face. Today a card of a spoken clip sits at the fixed
height of its look, which covers the face on layouts with a face camera on top. `finished.pick_spot` already looks for a
free spot for finished edits (`card["center_y"]`); the same choice is wanted for all cards.

## What a context card may say

A card says only what the finished clip says or shows. It used to be asked for facts that are NOT said in the clip, and it
showed things no viewer could confirm, once even our own campaign. CARD6 to CARD13 replace that.

- `said`: the words of the clip as it is cut when the card is judged, in order (empty for a clip without speech).
- `seen`: true when frames of the clip were given to the writer (clips without speech and finished edits).
- `names`: the words of the campaign title (the source title when there is none), the footage name of a clip written from
  its frames, and the campaign brief, used for names only.
- Comparing words ignores case, accent encoding (NFC/NFD), and punctuation (including commas inside numbers); combining
  marks stay attached to their word. Numbers are equal when their value is equal ("60,000" = "60000", "1.2x" = "1.2",
  "200mph" = 200, "1st" = 1; spelled cardinal numbers including thirteen to ninety-nine, hundred, "a hundred", and
  compounds with thousand, million or billion such as "ten thousand" = "10,000" and "two million" = "2 million";
  "16 million" = "16M" = "16,000,000"; "200 000" is also read as 200,000). Standalone "one" is not taken as a number, and
  a digit inside a name ("S9") belongs to the name.
  A period, question mark, exclamation mark or colon ends a number: "He scored 5. Thousand fans" holds 5, not 5,000.
  "200 000," before a comma is 200,000. A bare "hundred" is 100. ".5" is 0.5. A small "m" written onto a number ("100m",
  "16m") can mean metres, minutes or millions, so such a number is equal only to the same number with a small "m".
  Straight and curly apostrophes are the same. These rules hold for every comparison in CARD7 to CARD11, except that
  the proof of CARD7 is compared by words, not by value.
- With each card the writer returns `card_proof`: the exact words of the clip that carry the card, or, when `seen`, the
  text or thing in the frames that carries it.

- **CARD6** Sources. The writer is told to use only the clip's own words, what the attached frames show, and names from
  the campaign or source. What was said before the clip is not a source for the card, and never what the campaign, its
  brief or its title says happens.
- **CARD7** Proof. A card is accepted only with a proof. Not `seen`: `card_proof` is at least 3 words long and stands in
  `said`, word for word and in one piece. `seen`: `card_proof` is not empty. A missing, empty or wrong proof refuses the
  card (`no_proof`). "Word for word" is about words, not values: a proof that writes "10,000" where the clip says "ten
  thousand" is a wrong proof. Only the spelling differences that make no other word are ignored (case, accents,
  apostrophes, commas and spaces inside the digits of one number, punctuation).
- **CARD8** Numbers. Every number in the card is in `said`, or, when `seen`, in `card_proof`. A number that is only in the
  title, the brief or before the clip refuses the card (`number_not_in_clip`).
- **CARD9** Names. Every word of the card that starts with a capital letter, except the first word of the card, is in
  `said`, in `names`, or, when `seen`, in `card_proof`. This also holds for a word after a period, a colon or any other
  mark: a card is one sentence, and the writer is told so. "I" and its short forms are no names. Otherwise the card is
  refused (`name_not_in_clip`).
- **CARD10** Never the campaign. A card with one of the words campaign, clipping, clipper, payout, CPM, brief, submission
  (also in the plural) is refused (`campaign_talk`), unless that word, singular or plural as written or without its s, is
  in `said`. A name from `names` does not excuse it. Pay per views is always refused: an amount of money, or a word for paying or earning with an amount,
  per view or per any number of views, in every way of writing the numbers ("$2 per 1,000 views", "$2k per 1M views",
  "$2 per 1 000 views", "$2 per view"). A rate without money or pay ("10 likes per 1,000 views") is not pay per views.
- **CARD11** Something new next to the hook. Repeating what is said in the clip is allowed, the old reason
  `restates_audio` is gone. Repeating the hook is not: when more than 60 % of the card's words of 4 or more letters are in
  one of the clip's valid hook texts, the card is refused (`repeats_hook`). Cards with fewer than 3 such words are not
  judged by this. Only hook texts that can be shown count: with `hook_overlay` false there are none. When a hook text is
  rewritten after the card was judged, the card is judged again by this rule against the new text, and a card that then
  repeats it is taken off the clip (CARD2, CARD12).
- **Reading numbers.** "500 hundred dollar bills" holds 500 and 100, not 50,000. "Five thousand six thousand" holds 5,000
  and 6,000, not 11,000. "Too long" for a card means more than 22 words.
- **Brief violation.** `violates_brief` of a plan refuses the clip for every value that is not false, 0, empty or missing.
  A wrong type never lets a clip pass that a true value would refuse, and never touches another clip.
- **CARD12** A refusal costs only the card. The reason is in `card_reject`, in this order when several apply: the
  existing checks (meta text, too short, too long), CARD10, CARD7, CARD8, CARD9, CARD11. The clip is then treated as a clip
  without a card (CARD2). Hook, voice-over and storyline rules do not change.
- **CARD13** Written for the cut. The plan is made for a whole moment, the clip is often a part of it. When the words of
  the cut clip differ from the words the writer saw, the card and its proof are asked again, from the words of the cut
  only, in one call for all such clips of a source. That answer replaces the planned card, and CARD6 to CARD12 judge it. If
  the call fails, or gives nothing for a clip, that clip has no card (`too_short`), never the planned one. Clips without
  speech and finished edits are not cut after planning, so they are not asked again. This holds for storylines too: `said`
  is always the words left after every cut and every trim of an opening or an end, in all segments.
  Clips without a usable answer are asked once more, together in one second call, before they go without a card. A clip
  whose words changed is asked also when the plan said that its card adds nothing. The new card is then judged by the rules alone.
  When the plan said that the card adds nothing and no new card comes either, no card was tried: the refusal reason is
  null, not `too_short`.
- **CARD14** Broken answers. An answer of the writer or of the judge that has the wrong shape (no list of clips, an entry
  that is no object, an index that is missing, no whole number, or true or false, a text that is no text) counts as no
  answer for that clip. It never stops the run, never changes another clip, and never puts anything but the writer's own
  text on screen. An index written as text ("0") counts as that number. Of two entries for one clip the first usable one
  counts. Usable means the right shape: an empty card or a card that a rule refuses is still the answer of that clip. This
  also holds for the answer that proposes storylines: a broken proposal is dropped, the others and all clips stay.
  The scores of a moment count as the answer of a judge too: a score that is no number counts as 0 for that moment only.
  Before that, a moment whose answer in a shared call holds such a score is scored once more on its own; the 0 is only for a
  score that is broken there too.
- **CARD16** Taking a card off never stops the run. For every set of clips and every subset whose card is taken off after a
  hook was rewritten, for every two-layer share and clip limit: the stage ends normally with the remaining clips, or with
  "no clip passed" when none remains, and every clip that is left out has its reason on record.
- **CARD15** Frames. `seen` is true only when at least one frame was really given to the writer. A finished edit whose
  frames could not be read is judged like a spoken clip.

This does not prove that a sentence means what its proof says. The caption check of the ops repo (CAP2, CAP3) compares the
finished file again, and new clips stay on hold until that runs.

## Home screen: the bot's numbers

Decided in `app/src/desk/model.ts`, pure functions of a status document `s` and a clock `now` (ms). Entry point
`toDesk(s, now)`. `U` below means unknown (`null`), shown as the word "Unknown" and never as 0.

- **OP1** Paid, approved, pending and estimate are four separate figures: `paid = num(s.earnings.paid_usd)`,
  `approved = num(s.money.approved_net_usd)`, `pending = num(s.money.pending_net_usd)`, estimate by OP3. Changing one
  input changes only its own figure. No figure is a sum of others. Approved and pending cover only the posts the
  marketplaces were read for: with `read < posts` the figure says "read of posts posts read" (OP17). Approved and paid lead: they stand
  first, in this order and in the same, largest size. `earnings.est_usd` and `est_usd` of a post that has not reached its need (OP6) are
  never drawn as money.
- **OP2** `num(v) = v` if v is a finite number and v >= 0, else `U`. No string is converted. `fmtUsd(U)` and
  `fmtCount(U)` are "Unknown". `num(0) = 0`: a real zero stays a zero. An unknown figure has this one word on every screen, the
  estimate on Home included. A list of `s` that is not a list counts as absent, and an entry of a list that is not an object
  is left out: neither stops a screen. Everywhere a count is drawn, 1 is singular ("1 post", "1 clip", "1 view", "1 campaign", "1 day ago") and every other number is plural.
- **OP3** Estimate = sum of OP12 over the waiting posts, W = the posts of `s.posts` in state pending that are not settled
  (OP25: approved amount above 0 or paid amount above 0), no warm-up (OP15) and not unpaid (OP22). In this order: `s.posts` absent: `U`. W empty and `posts_omitted` 0 or absent: 0, with the words "No posts waiting".
  No post of `s.posts` has a field `need` or `est_payable_usd`: `U`. Every estimate in W is `U`, or W is empty and posts were omitted: `U`.
  `earnings.est_usd` is never used, because it ignores smallest payouts, and `earnings.est_payable_usd` is not used either,
  because it also holds posts that are paid or approved already. A known figure is drawn in the words of OP25 under "Our estimate". It names
  how many posts reach the smallest payout (estimate above 0), how many were left out (those of W whose own estimate is `U`,
  plus `posts_omitted`), and for how many posts in the sum the minimum (OP6) is unknown: "minimum unknown for k".
- **OP4** A post whose views are `U` is drawn as "Not read", its `viewsAt` is `U`, and its estimate is `U`.
- **OP5** State of a post, first match wins (`own` = submission, `market` = market_status, `payout` = payout_status, case
  ignored; "none" in market, payout or a note counts as absent): status failed or failed_safe: failed. own paid, or payout paid, complete or completed: paid. market or own rejected:
  rejected. market missing_on_cr: unknown, with the reason "The marketplace does not list it any more". market or own
  approved: approved. own submitted: pending. A state by OP16. own expired: not submitted, because the bot gave up on submitting it. Its reason comes
  from `submission_ref`: "older than ..." is "Not submitted in time", "required sound missing..." is "Wants a set sound on the clip", else none. Warm-up (OP15): warm-up. Unpaid (OP22): unpaid. own "not needed": no campaign.
  own is the text "none", the bot's word for "there is no submission": not submitted when the post has a campaign, else no
  campaign. Anything else: unknown. That includes own null or absent, because the bot sends null when it could not read
  its submissions.
- **OP6** Views before a post pays: `n = num(need)`, or `num(min_views)` when that is `U`. `n = 0` or `U` gives `U`,
  because a stored 0 means the site states no minimum, not that there is none. From `min_views` alone it is a lower bound
  and is drawn as "n or more".
- **OP7** `age(t) = max(0, now - t)` in minutes. It is `U` when t is absent, unreadable or more than 5 minutes ahead of
  `now`. The status is stale if and only if `age(s.time)` is `U` or > 30. Views are old if and only if
  `age(earnings.last_tracked)` is `U` or > 720.
- **OP8** Posts today of account a: `U` when `posts_today` is null, absent or not an object. When it names a: `num(posts_today[a])`, so a
  null or invalid count is `U` and not 0. When it does not name a: 0, because the bot lists only accounts that posted. On Home, `U` is drawn as
  "Unknown" in place of "n today" for each account concerned.
- **OP9** Accounts shown = accounts of post_plan, then of posts_today, then of the posts, each once, in that order.
  The posts are `posts`, or `recent_posts` when that is not sent. A failed try is not drawn in a row of Home.
  The posts of an account are ordered by time posted, oldest first. Posts without a readable `posted_at` come last, in the
  order they were sent. Every post in `s` belongs to exactly one account.
- **OP10** Next post of an account: `at = next_slot_at`, `clip = clip_title`, else the campaign. `would_post` is "Due now"
  without `at`. The waiting reasons, which only mean "its time has not come", are exactly those that start with
  "no pacing slot", "machine-wide post gap" or "outside active hours". They are not drawn. Every other reason is drawn; one
  the app does not know is shown as the bot wrote it. `next_slot_at` null means that the
  bot has set no time, for example because it depends on a draw it has not made. With a waiting reason or none it is drawn as
  "Not set yet", with another reason that reason is drawn, and a time is never guessed. Absent, the time is unknown.
  The column is drawn if and only if at least one row of `post_plan` is `would_post`, has a
  time or a clip, is switched off (`active` false), has a reason that is not a waiting reason, or is "Not set yet". Else one line says that
  the next posts are unknown, and why. While the column is drawn, an account without all of these says "No reason given",
  and one that `post_plan` does not name says "Not in the plan".
  A reason that starts with "no eligible clip" means that there is no clip for the slot: only that and why is drawn, never a time or "Due now".
- **OP11** "Needs you" holds: stale status; else a posting loop that is not alive; a paused bot; each account block; each
  entry of `needs_you`; each
  muted lane with status needs_owner that is not stopped on purpose (OS7); each line of `errors` that a person must act on (OP24); each unreadable-data line (OP23). An entry of `needs_you` is one account and one `code`: login_required "is signed out",
  security_check "is asked for a security check", action_blocked "was limited by the platform", any other "was stopped", with its `since` when that is
  readable. It is left out when `blocks` already names the same account for the same thing (login_required; captcha or challenge for security_check;
  action_block for action_blocked), so nothing is asked twice; of equal entries the first is drawn. Each entry of the list names what stopped, what the owner does (or "Nothing for you to do") and what
  happens next; raw error text is only behind "Technical details". A stop is "on purpose" if and only if `on_purpose` is true, or
  `on_purpose` is absent and both signature and time equal the one listed stop: `sig` "2a87cd64c39d" and `muted_at`
  "2027-01-31T23:51:08+00:00", compared as text. `on_purpose` null means that the bot does
  not know who stopped it, and the text says so. `until` (words) is drawn for every stop in the list that has it as "Starts again
  when ...", and a readable `until_at` E, in the reader's own time zone, as "... or E at the latest", or "Starts again E at the latest"
  without `until`. When E is over: "Should have started again E". The known texts of the bot are drawn in plain words: "new bot code is
  installed", alone or before ", or ...", is "after the next update". Any other text, and a time that an older bot has inside `until`, is drawn as sent.
  The list is empty if and only if none of
  these hold. `needsKnown` is true if and only if `blocks` and `muted` are both lists that hold only objects, and `needs_you` is one too or
  absent (an older bot). `blocks`, `muted` or `needs_you` null (or `blocks` or `muted` absent) means that the bot could not check whether an
  account or lane is stopped, so `needsKnown` is false. Any other type (0, false, a text, an object) is read as absent and never stops the
  screen; while `needsKnown` is false (and not during the first read of OS2), "Needs you" on Home says "Unknown whether an account is stopped",
  never says "Nothing right now", and still shows every known entry of "Needs you".
- **OP12** Estimate of one post: `U` unless its state is pending and it is not settled (OP25). `U` when views or OP6 are `U`. 0 when views
  are below OP6. Else `num(est_usd)` if `num(need) > 0`, and `U` if only `min_views` is known. When the post has the field
  `est_payable_usd` and its views are known, that is its estimate, null as `U`: the bot already applied the smallest payout. It is used as sent
  also when OP6 is `U`; the text then says that the minimum is unknown (on Home by OP3, in the dialog of the post beside the estimate).
- **OP13** Pay rate of a post: the campaign's cpm for the post's platform, only when exactly one campaign has the post's
  `campaign_key`, or its title when the post has no key. Otherwise `U`.
- **OP14** View bars share one scale: `meter(v, top) = min(1, v / top)`, and 0 when top is 0, where top is the largest
  known view count among the posts drawn. A post with unknown views has no bar.
- **OP20** Short of its need: a post is short if and only if it is no warm-up and not unpaid, its state is pending or approved, its views v and its need n (OP6) are
  known, and v < n. Home and Clips then draw "v" with "of n views needed" ("of n or more views needed" for a lower bound), and no bar, because
  the bar of OP14 compares posts and would look like progress. No amount of dollars stands beside it.
- **OP21** A post of Home without a campaign shows its title in that place.
- **OP15** Warm-up: `warmup` is true, or the campaign field is "warm-up" or starts with "warm-up: ". Such a post or stored
  clip has no campaign and no estimate, whatever its submission or a marketplace says, and what stands behind the colon is never drawn as a campaign.
- **OP22** Unpaid: `unpaid` of a post is true and it is no warm-up (OP15). Such a post is made to grow the channel. It has no campaign and no
  estimate, whatever other fields say, and its state by OP5 is drawn as "Not paid, grows the channel", never as "No campaign" or "Not
  submitted". A failed, unconfirmed or lost one keeps that state, and its dialog says "Not paid, grows the channel" beside it. It is no problem and has no warning
  colour. `unpaid` null or absent says nothing: OP5 goes on.
- **OP23** Unreadable data: each text of `errors` that starts with "unreadable data:" is one entry of the list of OP11, last in it and in the
  order sent, with "Nothing for you to do". `errors` that is no list, and members that are no text, are skipped. With `unreadable data: <table>: <n> ...`
  and n a whole number of at least 1, the entry reads by table: metrics "n view counts could not be read", "The views shown here leave them out.";
  campaigns "n campaigns could not be read", "They are missing from this app until the bot can read them again."; submissions "n payouts could not
  be read", "Paid out may be higher than shown here." For n = 1 the words are singular. Any other table or shape: "Some of the bot's data could not be
  read", "Some figures here may be incomplete." The line as sent, with its ids, is only behind "Technical details". Every other text is drawn by OP24.
- **OP24** Problems the bot reports: let L be the texts of `errors` with at least one visible character that do not start with "unreadable data:". For all l in L: l is
  drawn exactly once, in the order sent, either in "Needs you" or under "Bot problems", and never in both. Equal lines are drawn as often as they were sent. l is in "Needs you" (after the
  stops of OP11, before the entries of OP23) if and only if it has one of these shapes (case ignored except for the fifth, first match wins):
  1. holds "no space left on device", "not enough space on the disk" or "database or disk is full": "The disk of the PC is full", act "Free up space on the PC";
  2. holds "database disk image is malformed" or "file is not a database": "The bot's database is damaged", act "Ask for a repair";
  3. starts with "pull failed: " and holds "authentication failed", "could not read username", "could not read password", "permission denied (publickey", or
     "invalid username or" with "password" or "token": "The bot is signed out of GitHub", act "Sign in to GitHub on the PC";
  4. starts with "pull failed: " and holds "not possible to fast-forward", "diverg", "would be overwritten", "unmerged", "unresolved conflict" or "not concluded your merge":
     "The bot cannot install its updates", act "Ask for a repair";
  5. starts with "commands.json:", or with "commands.json unreadable: " and JSONDecodeError, UnicodeDecodeError or ValueError: "The bot cannot read its list of commands", act "Ask for a repair".
  Every other l is under "Bot problems": one quiet entry below the list, without a warning colour. It is closed at first and reads "Bot problems, k", k the number
  of its lines. Opened, it says "Nothing for you to do." once and names every line. A line of a known shape has a sentence
  of its own, and where it is known one on what it means here or what comes next: a timeout, a failed pull, a used up time budget, a skipped, refused or waiting command, and a step
  that broke off (`<step>: <kind of error>: <text>`, the steps by name in `problems.ts`). Any other l reads exactly "The bot reported a problem." The line as sent is
  always there, and only behind "Technical details". k = 0: no entry "Bot problems". Entries of "Bot problems" do not count when "Needs you" says "Nothing right now".
- **OP25** Settled post: a post is settled if and only if its state is approved or paid, or its approved amount (OP19) is above 0, or its paid amount is above 0. The dialog of a settled post
  shows its approved and its paid amount, those that are known, and never "Our estimate"; with neither known it says "Unknown" under the name of its state. The dialog
  of a post that is not settled shows no approved amount, not even a known 0. No post ever shows an estimate and an amount of money it got side by side. Words of an estimate e, on every screen:
  `U` is "Unknown"; e > 0 that rounds to $0.00 (e < 0.005) is "under $0.01", without "~"; else "~" and e with two decimals. A real 0 is never "under $0.01".
- **OP26** Pay rates are never rounded: a rate r (OP13, `cpm`) is drawn with all its decimals, at least two, and no zeros behind the second decimal that say nothing: 0.405 is "$0.405", 0.4 is
  "$0.40", 2 is "$2.00". Two platforms are one group (CA3) if and only if their rates are equal as drawn, so 0.405 and 0.41 never merge. Every amount of money that is no rate keeps two decimals.
- **OP16** Delivery, by `status` of a post: pending "Being posted", unknown "Not confirmed", lost "Not found online", failed
  and failed_safe "Posting failed". Except for failed, a known state of the submission wins. For the last three `error` is the reason
  when no `rejection_note` is there, in plain words when these are known. `failure_code` decides first: security_check "The platform asked for a security check",
  login_required "The account was signed out", action_blocked "The platform limited this account", copyright "Stopped because of a copyright notice",
  interrupted "The upload was interrupted", bot_fault "A fault in the bot stopped it", page_step_failed "The upload page did not work as expected". These also hold
  without an `error`. With "other", an unknown code or none, the text of a failed post decides: "blocked: login_required" is "The account was signed out", "blocked:
  challenge" is "The platform asked for a security check", a text that starts with "step failed" or with the name of a program error ("...Error:") is "The upload page did
  not work as expected". The text as sent is then in the dialog of the post, behind "Technical details". Any other text is drawn as sent.
  `tried_at` is when the bot tried. A post without `posted_at` is dated by it: its age, its place in a list by time (CL6) and its name (CL7). The dialog calls it
  "Tried", as it does for every failed post, and never "Posted".
- **OP17** Coverage "n of m posts read" is drawn if and only if n and m are both known and n < m.
- **OP18** Clips ready: the number of `stored_clips` in state ready, when that list is sent in full (`stored_clips_omitted` is
  0 or absent). Else `clips.ready`. A bot with AD17 sends the same number in both; an older one also counts clips of campaigns it
  holds in `clips.ready`.
- **OP19** Approved amount of one post: `num(net_usd)` of the post. While that is `U`, the app's own submission of the same post fills it
  (CL2, CL3). It is drawn as "Approved for this post" when the post is settled (OP25) and it is known, and as "Unknown" when the post is approved and it is not. It is
  never added to a figure of OP1.

What the home screen does:

- **OS1** Home, Clips, Campaigns and Research change nothing at the bot. The controls that worked before (submit, sign in,
  search, queue, link a reel) act only on this computer's own app, as they did before.
- **OS2** Four states: first read running (placeholders), first read failed (the reason, Try again, Go to Studio), loaded,
  and loaded with a failed newer read. In the last one the previous numbers stay with their age, and above them stand the
  reason, "Showing the last read" and Try again. The last good status is kept on this computer over a restart (BR1), so "loaded" also
  holds for a start whose read runs or failed: the kept numbers are drawn at once, before the first read has ended, with their age
  ("Bot reported ... ago") and "Reading", and not placeholders. When none could be kept, the first two states apply.
  While the newest read has failed, nobody
  can tell whether the bot is quiet: the stale entry of OP11 then reads "The bot cannot be read right now". While the first
  read after a start runs over kept numbers, that entry is left out and an empty list says "Reading".
- **OS9** Clips, Campaigns and Research, while nothing of the bot was ever read here: the reason and Try again stand on top,
  on every computer. What this app knows itself is still drawn below.
- **OS3** It reads again every 3 minutes while visible. Ages are redrawn every 30 seconds. Two reads never overlap.
- **OS4** Per account the three newest posts of the snapshot are drawn, newest beside the next slot. Posts without a readable time
  are drawn only when fewer than three have one.
- **OS5** A post opens a dialog. Escape, Close and a click outside close it, and focus returns to the post. A rejected
  post shows its reason, or "Reason unknown".
- **OS7** A stop on purpose (OP11) is never in "Needs you", and it does not count when that list says "Nothing right now". Each
  one is exactly one line of its own, apart from the list and without a warning colour: "<what>: stopped on purpose".
  Every muted lane with status needs_owner is therefore in exactly one of the two places.
- **OS8** "Views by posting time" on Home is the graph of Clips over the posts of all accounts that have known views and a known time. On Clips it is over
  the rows of the chosen account, campaign and state. With fewer than two such posts the whole block is left out on both screens, title and count included, and no gap stands in its place. A mark opens its post.
- **OS6** Only https addresses are opened. The platform's sign stands in a box in place of a picture until the picture is there, and
  for good when it cannot be loaded. Without an address of a picture there is no box: a row shows the small sign alone, a post on Home nothing,
  because its account shows the sign. YouTube answers a missing picture with a blank one of 120 by 90: that counts as not
  loaded.
- **OS10** The picture of a YouTube post comes from `https://i.ytimg.com/vi/<id>/` and only for an id of exactly 11 letters, digits, "_"
  or "-", taken from a youtube.com/shorts/, youtube.com/watch?v= or youtu.be/ address over https. The id ends the path (one closing "/" is
  allowed, a query such as `?si=` too): with anything more there is no id. The upright picture (`oardefault.jpg`) is tried
  first, then `hqdefault.jpg`, which every video has. The `thumb_url` of a post or stored clip
  is used if and only if it is https on exactly `i.ytimg.com`, else it counts as absent: no other host is asked for their pictures.
  Research is the exception: the `thumbnail` of a reference or of footage is used from any host, if and only if it is https, and the
  sign stands there when it cannot be loaded (OS6).
- **OS11** On Home, Clips, Campaigns and Research, from 900 to 1600 px and with the pictures loaded, no words and no picture lie over
  other words or another picture. In a narrow post on Home the needed views and the state wrap; the campaign or title is cut with "...".

## The four screens around it

`AC` accounts, `BR` start, `CL` clips (`desk/clips.ts`), `CA` campaigns (`desk/campaigns.ts`), `RE` research
(`desk/learn.ts`). `U` and `num` as above.

- **AC1** Name of account a: the handle the bot sends, else a itself. An Instagram
  handle has exactly one leading "@", another one has none, however many were sent.
- **BR1** An onboarded start opens Home if and only if this computer has read the bot successfully at least once. Nothing takes that
  back: not being offline, and not `gh_missing`, `signed_out` or `no_access` after a good read. Otherwise it opens Studio. The data
  of the last good read is saved on disk, and each good read replaces it. The place is `localStorage` of the app's window: key `desk.last`
  holds the status document as JSON, as it was read, and key `desk.readable` holds "1". No Tauri command takes part. A freshly started app whose
  first read fails shows that data on Home, Clips, Campaigns and Research, with its age and that it could not read now. When it
  could not be saved or is damaged, Home shows the reason and Try again. A read that ends later never moves the person to another screen.
- **CL1** `postKey(url)` is equal for two addresses of one post: the video id on YouTube (shorts, watch, youtu.be), the post
  code on Instagram (reel, reels, p), else host without www or m plus the path. Query and closing slash do not count.
- **CL2** One row per post. Bot rows come first and win; an Instagram link or a submission with the same CL1 key (or, for a
  link, the same job and clip) only fills fields that are `U`. A stored clip whose `clip_id` is among the posts is not
  listed again. A clip rendered here that matches no row is listed as "Not posted".
- **CL3** Money and views of a submission are `U` until `last_synced_at` is set, because the table stores 0 for "never read".
  After a sync with `views_to_min > 0`, a missing OP6 is `marketplace_views + views_to_min`. Payouts of a marketplace that
  was never read are all "Unknown"; "Together" is the app's own total and is drawn once
  one marketplace was read.
- **CL4** State from a submission: approved, paid, pending and rejected keep their name, all else is unknown. It is used only
  when the bot's state is unknown or not submitted.
- **CL5** Account views are the total the bot sends, else `U`. They are never added up from the rows shown.
  An incomplete total says how many posts it covers (OP17). It includes warm-ups, `earnings.views` on Home does not.
  `earnings.views_with_warmups` is the sum over the accounts: when known it is drawn at "All accounts" in Clips, and on Home as
  "... with warm-ups" beside the total when the two differ. When it is `U` neither is drawn, and the app does not add it up itself.
  With `earnings.tracked` = 0, the total views is U (shown as Unknown), never 0.
- **CL6** Sorting changes no row. A row without the sorted number comes last.
- **CL7** Name of a clip: title, else campaign, else account and time. The word "Untitled" is never shown.
- **CL8** A failed try is a row if and only if its clip has no other post, no stored clip and no later try. A failed try
  without a `clip_id` is always a row. It is not counted as posted. One exception: a stored clip with `why_code` "post_failed" only says that posting failed. It
  gives way to the newest failed try of its clip, which says why and when; without such a try it stays a row.
- **CL9** The filters are exactly eight, in this order and always all drawn: All = every row; Ready = ready, being posted; Waiting = waiting for its
  slot; Held = held back;
  Pending = pending; Approved = approved; Paid = paid; Problems = rejected, not submitted, will not be posted, not
  confirmed, not found online, posting failed, unknown. A clip that waits or is held back is no problem of a post and has no warning colour. A row is in
  at most one of the last seven. Warm-up, unpaid, no campaign
  and not posted (made in this app) are in "All" only. So All = the sum of the other seven plus those four. Every count is
  taken after the account and campaign filters. Each row shows its exact state, whatever the filter.
- **CL11** Reason of a stored clip = `why`, without the leading words "Held by hand:", then "hand-made," or "rule:", which the state already says or
  which say nothing to the reader. An id of an account that the status names is replaced by its name (AC1), only as a whole word. The rest is as sent, with
  a capital first. "Held by hand." alone is "No reason written down". "No account yet" is drawn only for a stored clip without a reason, because a reason
  can name the account. The dialog of a clip that is not posted draws pay and needed views only when they are known.
- **CL12** A stored clip in state held is planned if and only if its `why_code` is "waits_for_slot"; when `why_code` is absent, null or no text (an older
  bot), if and only if `why`, without spaces and one full stop at its end, ends with ", waits for its slot" (case does not count). Its state is then
  "Waiting for its slot", and its reason is the CL11 text without that ending. Every other held clip is "Held back", also
  one that waits for a check, a campaign or another clip, because nothing says that it will be posted. `why_code` changes no other state, and a code is never
  drawn: `why` has the words. The dialog of a held clip, planned or not, says "Held" with the age of `held_at` when that is readable.
- **CL10** Clips and Campaigns with no row to draw. The bot was never read on this computer, and the read failed: the reason and Try
  again (OS9), and that the clips or campaigns are unknown. A list that the bot could not read (null) or did not send: that this list
  is unknown, and why. For Clips this holds for the posts and for the stored clips each, so `posts` [] with `stored_clips` null says
  that the stored clips are unknown. "No clips yet", "No campaigns read yet" and the hint about the add-on are only for all other cases.
  With rows drawn, a line below them names the stored clips as unknown in the same cases.
- **CA1** One row per campaign. App and bot rows join by id, else by the marketplace's own id, else by page
  address (CL1), else by marketplace and title. The last three count only when they are there exactly once on each side. The
  marketplace's own id is `market_id` for the bot, and for the app its id without the prefix "clipster-" or "vyro-" of its own
  marketplace. It joins only campaigns of one marketplace. The bot's fields win; the app fills only `U`.
- **CA2** Budget left = `max(0, total - spent)`, only when both are known, else `U`. For a campaign of the app its own remaining
  value comes first, and without one the same formula over its total and spent. By CA1 it fills a bot row whose own is `U`.
  `budget_read_at` is when the bot read that budget: it is drawn as "read ... ago" beside the bot's own budget left, only when both are known, and never
  beside a budget that the app filled in.
- **CA3** Views before a campaign pays, per platform: `need`, exact; else `min_views` as "n or more"; 0 counts as `U`.
  Pay and needed views of a list row share one form (`byFigure`): platforms with the same figure are one group. Every group, in the
  order of its first rate (CA7), has a line of its own in the same form and size: figure first, then its platforms beside it:
  "$1.00 Instagram, TikTok", then "$0.75 YouTube". Platforms never stand below their figure: in a narrow window the list of platforms
  breaks only within its own column, right of the figure. Only when even one platform name
  does not fit beside it, "2,000 or more" breaks too. No text runs into the next column. Needed views equal for all platforms name no platform. A group
  whose needed views are unknown says "Unknown YouTube". Platforms without a rate are left out of the pay, not of the needed views.
- **CA4** Standing, first match wins: status closed, ended, expired, full or done, or `closed` true and status not gated:
  closed. Blocked (CA9), `paused` true, status gated or status paused: skipped. Status not joined: not joined. Worked on
  if and only if the bot may post for it, and a free account has a clip ready, or our last post for it is at most 3 days
  old and its footage is not used up. Failed tries are not posts here. Else: joined. The bot may post for it: with
  `expected`, if and only if at least one account is known to be free of blocks (CA9); without it, if and only if `paused`
  and `closed` are both false. `paused` null means not known. With neither nobody can tell, so nothing is "Worked on".
- **CA12** Reason of a skipped campaign. `paused` true: `paused_why` in plain words (CA5). gated: each code of `gated_why` in plain words,
  an unknown code by CA13. These stand first, the reasons of `blocked` follow, none twice. Only when none of them names a reason: `paused`
  true gives "Its budget is used up" when CA2 is 0, else "Paused or out of budget"; gated gives "Does not pass the checks of
  the bot". `paused_why` "paused" names no reason. `paused_why` and `gated_why` are not read when the campaign is not paused or gated.
- **CA5** Every blocking code becomes at least one non-empty reason. Codes are words of letters, digits, "_" and ":". A text
  that is only codes, separated by commas or semicolons, gives one reason per code, with or without "requirements: " in
  front. A code the app does not know is no
  reason in words (CA13). No reason shows an underscore, except inside a web address. The
  app's own `gate_reasons` follow the same rule.
- **CA13** Codes the app does not know, among reasons, warnings and failed checks, are drawn only in the dialog of the campaign, behind
  "Technical details", as the bot wrote them. A campaign or account that has only such codes as reasons says "Reason unknown". With a reason in
  words beside it, "Reason unknown" is not drawn.
- **CA14** The bot may send fewer campaigns than it knows. n = the number of campaigns it sent, k = the sum of the known `sources[].live`. Every source has a
  known `live`: with k > n a line below the list says both numbers, k as exact. At least one source has none (null, absent or invalid): k is never drawn
  as a total; with k > n the line says "n of at least k", else there is no line. No list of campaigns, or no source at all: no line. A list that is cut
  never looks like all there is.
- **CA6** `"a 7, b 1"` gives (a, 7), (b, 1), largest first. Parts of another form are left out.
- **CA7** Rates are ordered by dollars, highest first. At the same rate the platform with known needed views comes first.
- **CA8** Rows are ordered by standing (worked on, joined, skipped, not joined, closed), clips ready, posted, highest rate,
  title.
- **CA9** A row of `expected` belongs to a campaign by id, else by a title that one campaign has. With such rows a campaign
  is blocked if and only if every account is; without them, if and only if `campaigns[].blocked` is not empty. When
  `expected` is there in full and names no account for a joined campaign, the reason is "Fits none of our accounts".
- **CA10** "No pay expected" is drawn if and only if `expected` has rows for the campaign and `expected_usd` is 0 in all of
  them. The reason speaks for the free account whose usual views come closest to the need, with both numbers rounded to
  two digits (exact when they would look alike). An assumed need says "Probably needs". Unknown views are never a 0.
- **CA11** Expected pay above 0 is drawn as "up to", with "~", the largest of the accounts, or as "under $0.01" (OP25). It is never added to OP1.
- **RE1** Lessons come only from `research.learned`; absent is `U` and is said so. Known dimensions, drawn first and in this
  order: hook_archetype "Opening", length_bucket "Length", caption_preset "Caption style", hour_block "Time of day",
  campaign_group "Campaign". Any other dimension follows in the order sent, under its own name without underscores. None is
  dropped silently. A group without a count above 0 is left
  out. Its number is the average views of one post of the group: `num(views_mean)`. Absent or null it is "Unknown". `value_mean_usd` never stands in for
  it, because that estimate leaves out the smallest payment. `share` is never drawn, not as a percentage either.
  "campaign_group" is "<marketplace>:<kind of pay>" and is drawn as the marketplace's name, with "paid per view" for cpm.
- **RE6** Every line of `research.changes` is drawn as one plain sentence, in the place RE7 gives it. The line as sent, with its shares and dollars, stands only behind "Technical
  details", for every line and also for one the app cannot read. First match wins, after "Learning:"; L is the lesson's name and G the group's (RE1):
  - "campaign group G priority xA->xB": "Campaign: G is picked more often" (B > A), "less often" (B < A), "as often as before" (B = A).
  - "pool for D kept at previous value": "L: kept as before", L from D.
  - "advisory only, G posts": "Time of day: G looked best".
  - "(best G: " anywhere: "L: G looked best". G is all that stands before the first colon with a space after it, so it may hold colons: "vyro:cpm".
  - "campaign group mix", "clip length mix", "hook style mix", "caption style mix" without a best: "L: the mix changed".
  - "paused": "Learning paused: too few posts yet". "active after": "Learning started". "reset": "Learning started over".
  - anything else: "The bot changed what it prefers".
  L comes from `dimension`; without that field from the words of the line. When neither names it, the last sentence is used. Below the sentence: "by estimated pay" for the first, third and fourth form,
  because the bot chose by that; then "k of n posts" (singular for 1, OP2) with k the posts of G ("over k posts", "k posts vs", or the last "k posts)." of the line) and
  n = `num(n_obs)`; and the age. k below 5 is drawn grey and says "too few". Without k: "n posts"; without n: "k posts"; without either, the count is left out.
- **RE7** Each line of `research.changes` has one topic: the lesson L that its sentence names (RE6, first five forms); "learning" for paused, active
  after and reset together; "other" for all lines with the last sentence together. Of each topic only the newest line by `ts` is drawn openly.
  All older lines, of all topics, stand behind one control below them, "Earlier, k" with k their number, closed at first; without older lines there is no control.
  Both lists go newest first; a line without a valid `ts` comes last and the order sent decides between equal times. No line is left out. The grey
  of RE6 holds in both lists: a newest line with too few posts stays grey and is not replaced by an older one with enough.
- **RE2** Every group of a lesson is drawn, none is cut, with its number of posts. Below 5 it is grey, says "too few" and stands after all groups with
  enough. Within each part: most views first, `U` last, then most posts. The bars are measured against the largest group drawn. A percentage is never drawn.
- **RE3** Typical views of a campaign = median over its posts with known views. Posts with unknown views are not counted.
  The first six are drawn, and a line says how many campaigns are not. The bars are measured against the largest one drawn.
- **RE4** One row per reference address, ordered by times its usual views, then views, `U` last. A dismissed or expired
  suggestion of the app is never used, whether the bot sends references or not. An address that the bot sends as dismissed or
  expired is left out also when the app suggests it.
- **RE5** While the bot was never read, or its newest read failed, a list with nothing to draw says "Unknown", and not that
  nothing was found. Rows of the last good read stay (OS2). Else, for `references` and `learned` each: `research` null, or the
  list null: the bot could not read it. `research` absent, or sent without the list: the bot does not send it. An empty
  list, or one without a usable row: there is nothing yet, said in words and not only by a heading.

## The app and the bot (app/src-tauri/src/bot.rs, scripts/)

Let V be the fixed verb list the app can send, P = {youtube, instagram, tiktok}, E = {publik, claude, gemini, ollama}.

- **APP1** Arguments are a list. No bot call goes through a shell.
- **APP2** A call reaches the bot only if every verb is in V, every platform is in P, every engine is in E, every clip
  action is in {approve, hold, drop, retry, post_next}, every campaign action is in {work, skip}, and every id or handle
  matches its pattern. No accepted id or handle starts with "-" or holds a space, a slash, a newline or ";".
- **APP3** Every command answers one JSON object: ok is true, or ok is false with a code and a sentence. A bot that
  writes no JSON object, does not start, or runs past the time limit gives ok false.
- **APP4** The answer of a call is the last line of the bot's output that is a JSON object. Only the bot's own exit is
  awaited: a child it leaves running never delays the answer past the limit plus 2 s.
- **APP5** The desk shows, in this order: the local bot if it has at least one account; else the remote file if it is set
  up and reads well; else the remote failure if it is set up; else "connect an account" if the local bot answered; else
  the local failure.
- **APP6** The released app never writes inside its own bundle and the shipped bot never pulls or rewrites its code.
- **APP7** The set of bot files shipped is the allow list of scripts/bot-files.mjs. A shipped file that matches a private
  pattern stops the build.
- **APP8** No repository, account, campaign or folder of the owner is built into the app. The remote desk is read only
  when the computer names its own source (AUTOCLIP_STATUS_REPO or remote.json).
## Accounts UI, local bot controls, onboarding and empty states

- **AU12** What is unknown is shown as unknown. running = null is "Unknown" with Start offered, never "Running" or
  "Stopped". An account only the remote bot knows is "Unknown" unless its stop reason names the sign-in. After
  account-add succeeds, a retry calls account-connect only. "A window was opened" is said only after ok.
  account-remove carries --purge only when the person ticked it.
- **AU13** The bot's PATH is <app home>/bin, then the bundled uv folder, then the old PATH in its order, then the
  folders of claude, ffmpeg and ffprobe found on the computer. <app home> is the same function everywhere.

Rules for `app/src/accounts/**`, `Home.tsx`, `Onboarding.tsx`, and new-user empty states.

- **AU1** Accounts on Home: each account row renders its platform mark (`youtube`, `instagram`, `tiktok`, each distinct),
  handle (AU2 / AC1), state in one or two words (`Connected`, `Sign in`, `Paused`, `Blocked`, `Wrong account`,
  `Not connected`), views, posts today, next post, and at most two primary inline controls in equal-width columns so
  every row lines up vertically: the tactile `Posting` on/off toggle switch (`role="switch"`) and at most one
  state-appropriate main button (`Sign in again` only for `sign_in_again` and `wrong_account`; `Resume` only when
  paused; `Connect` only when `not_connected`). Secondary actions (`Pause`, `Sign in again` when connected/paused/blocked,
  and `Disconnect`) live in one compact keyboard-operable `more` menu per row. Any unknown count (`null`) is drawn as
  `"Unknown"`, never `0`.
- **AU2** Account handle display: Instagram and TikTok handles carry exactly one leading `"@"`; YouTube channel names or
  handles are drawn without prepending a second `"@"`.
- **AU3** Disconnect confirmation: clicking `Disconnect` never calls `account-remove` directly. It opens a confirmation
  dialog naming the account and platform; `account-remove` is called if and only if the user confirms inside that dialog.
  Escape, Cancel, or a click outside closes the dialog without calling `account-remove`.
- **AU4** First-time posting confirmation: turning posting on for the first time (or when 0 accounts currently have
  posting on) opens a confirmation dialog that names every account (platform and handle) the bot will post to.
  `account-set` with `--posting true` (and `bot-start` when unconfirmed posting accounts exist) runs only after confirmation.
- **AU5** Posting safety and `wrong_account`: an account in state `wrong_account`, `not_connected`, `sign_in_again`, or
  `blocked` has its posting switch disabled and cannot turn posting on. Any account in state `wrong_account` is treated as
  `posting = false` regardless of stale data.
- **AU6** Connect and sign-in flow: connecting a new account calls `account-add` then `account-connect`; `Sign in again`
  calls `account-connect`. The UI displays `"Finish signing in there"` and provides `"Check sign-in"` calling `account-check`.
  The account connect flow never renders a password input (`input[type="password"]`) or asks for a password or code.
- **AU7** Header bot control and disambiguation: when both a remote bot and a local bot on this computer exist, the top
  bar names both explicitly (`"Remote bot, <age>"` and `"This computer: running"` with `Stop` or `"This computer: stopped"`
  with `Start`). When only the remote bot exists, it shows only `"Bot reported <age>"`. When only the local bot on this
  computer exists, it shows only `"Running"` with `Stop` or `"Stopped"` with `Start`.
- **AU8** First start (`Onboarding.tsx`): three steps: (1) AI engine (`publik`, `claude`, `gemini`, `ollama`, calling
  `set-llm`, reusing `PublikCard` and `KeyModal` without duplicating the startup sign-in gate), (2) Connect an account,
  (3) Go. Every step has a working Skip control and never blocks entering the app.
- **AU9** New-user empty states: when a new user has no bot snapshot and no accounts (Home), no campaigns (Campaigns), or
  no research data (Research), the screen renders one line and one button, never `$0.00`, `0 views`, or other zeros that
  look like results. When a bot snapshot is loaded, OP1..OP26, CL10, and RE1..RE7 stay true.
- **AU10** Layout and keyboard access at 1280, 960, and 400 px wide: numbers sit immediately beside the account name and
  state without a wide empty gap (recent post tiles align left under the account row), no horizontal scroll occurs
  (`scrollWidth <= clientWidth`), no text is clipped, and every control is keyboard reachable with a visible focus ring.

## Editor UI: Studio, Clip Editor, and Clips actions

- **ED1** Engine-supported caption presets: let `P_engine = keys(PRESETS)` in `pipeline/publikclip_pipeline/captions/ass.py` (`{classic, viral_gold, hormozi, beast, podcast_clean, gaming_punch, minimal, karaoke-pop}`). Every caption style offered in `Studio` and `ClipEditor` belongs to `P_engine`, and no preset `p not in P_engine` is rendered or selected. When a clip's stored preset is not in `P_engine`, the UI resolves it to `classic`.
- **ED2** Trim bounds and output duration: for a clip with edit window `[W0, W1]` and bounds `[s, e]`, `W0 <= s`, `e <= W1`, and `e - s >= 3.0` hold after every trim handle drag or step click. With `remove_dead_space = false`, `output_duration = e - s`. With `remove_dead_space = true`, `output_duration = max(0.5, (e - s) - sum_{i not in disabled_cuts} max(0, min(e, c_i.end) - max(s, c_i.start)))`.
- **ED3** Undo and redo history: let `H_past` and `H_future` be bounded stacks (max depth 50) of immutable `EditState` snapshots. Every user mutation appends the prior snapshot to `H_past`, clears `H_future`, and persists the new state. Clicking Undo (or `Cmd/Ctrl+Z`) pops the top of `H_past`, pushes the current state onto `H_future`, restores that snapshot, and persists it. Undo is disabled iff `|H_past| = 0`; Redo is disabled iff `|H_future| = 0`.
- **ED4** Editor status machine: `status.kind in {ready, saved, saving, rendering, failed}`. Starting a save sets `saving`, succeeding sets `saved`, starting render sets `rendering`, a render `result` with `ok = true` sets `ready`, and any error or render `result` with `ok = false` sets `failed` with a non-empty plain `detail` string rendered visibly in the editor.
- **ED5** Queue for connected accounts and `use_edit` sync: let `A_conn = {a in status().accounts : a.state = "connected"}`. The editor's "Queue for" control is rendered iff the clip has a real bot `clip_id` propagated from Clips -> App -> Review -> ClipEditor for that exact clip index (an invented `jobId:clipIndex` id is never constructed or sent, and a bot `clip_id` is never forwarded to sibling clip indices). Only accounts in `A_conn` are offered. The post-render step ("render finished, confirm `edit_hash` still matches disk, then call `use_edit`") runs outside the editor component at module/app level keyed by `(job_id, clip_index)`, so switching clips or closing the editor during a render never drops the render listener or the `bot_app("clip-set", ["--id", clip_id, "--action", "use_edit"])` call. On opening a bot clip with `has_saved_edit = true` and `render_current = true`, the editor sends `use_edit` again for the disk `edit_hash` and keeps "Queue for" disabled until `use_edit` answers `ok = true` (covering a prior `ok = false` refusal, a render that finished in the background, or an app close between render end and `use_edit`). While `use_edit` is in flight, has not answered `ok = true` for the `edit_hash` now on disk, or has answered `ok = false`, queueing stays disabled and any returned error reason is displayed visibly in the editor. Clicking "Queue for" calls `bot_app("clip-set", ["--id", clip_id, "--action", "post_next", "--account", a.id])` (never `approve`) only when `render_current = true` and, if `has_saved_edit = true`, `use_edit` has answered `ok = true` for the `edit_hash` now on disk; a bot clip with `has_saved_edit = false` needs no `use_edit`. When `A_conn = empty`, or `render_current = false`, or there are unrendered edits, the control is disabled (showing "Render first").
- **ED6** Clips "Open in editor" gate via `clip-job` and `editable`: when a status clip row carries `editable = false`, or when `bot_app("clip-job", ["--id", clip_id])` returns `ok = false` with `code = "job_gone"` or `code = "no_job"`, "Open in editor" is NOT rendered (never falling back to `post.job`) and a plain-word reason is shown in the dialog. Otherwise, opening a clip dialog queries `bot_app("clip-job", ["--id", clip_id])` when `clip_id` is present; "Open in editor" is rendered iff `clip-job` returns `ok = true` (or `clip_id` is absent and the clip is a local rendered job on this computer) and passes the real `clip_id` into the editor.
- **ED7** Clip queue controls: the five actions `approve`, `hold`, `drop`, `retry`, `post_next` in the Clips dialog map 1-to-1 to `bot_app("clip-set", ["--id", clip_id, "--action", action])`. Every invocation disables action buttons while in flight, displays the returned result or plain error in the dialog, and refreshes the Clips feed on `ok = true`.
- **ED8** Studio job routing and progress: in `Studio`, clicking a job with `rendered = true` opens its clips in the editor view; clicking a job with `rendered = false` resumes it. Progress rows label each stage in plain words (`Reading video`, `Transcribing speech`, `Finding speakers`, `Listening for reactions`, `Finding moments`, `Picking best clips`, `Framing vertical crop`, `Rendering clips`) with flat solid bars.
- **ED9** Bridge isolation: all `bot_app` calls live in `app/src/editor/bridge.ts`. When the Tauri runtime (`__TAURI_INTERNALS__`) is present, `botApp(verb, args)` calls `invoke("bot_app", { verb, args })`; otherwise it routes to the stateful browser-preview mock in `app/src/editor/mock.ts` preserving the same JSON contract.
- **ED10** Responsive layout and Clips density: across viewports `960 px`, `1280 px`, and `1600 px`, `Studio`, `ClipEditor`, and `Clips` have zero horizontal overflow (`scrollWidth <= clientWidth`), zero overlapping interactive controls, and at `1280 x 800` compact Clips rows (`ed-clips-list`) keep row height `<= 56 px` so more clips fit on one screen alongside the graph.
- **ED11** Headline burn-in, mobile sizing, and preview parity: `ClipEdit.headline` (`enabled`, `text`, `start`, `end`) is persisted in `<job_dir>/clip_edits.json` via `save_clip_edits` and returned by `edit context`; no `localStorage` copy exists. When `headline` is absent, disabled, empty, or `end <= start`, `build_ass` emits the exact same ASS document as before. When active, `build_ass` burns it on layer 2 via the existing ASS/libass path using bundled `Archivo Black` starting at `96 px` on a `1080x1920` frame and shrinking only when 2 lines do not fit inside `86%` of frame width; font size is never below `56 px`, and when 2 lines still do not fit at `56 px`, it expands to a 3rd line at `56 px`. If text still does not fit three lines at `56 px`, it is cut to three lines inside `86%` width and ends with `"..."`, and the editor shows a visible notice beside the headline text field whenever the text is cut so words are not lost without noticing. Its vertical center stays between `18%` and `20%` of frame height (`y = 374`, `19.48%`) with nothing drawn above `13%` (`y >= 250`). User characters `{`, `}`, `\`, `\N`, `\n`, `\h`, and line breaks are escaped so they appear as literal text and cannot alter ASS styling. The editor preview uses the identical layout algorithm (`layoutHeadline`) scaled by `stageWidth / 1080` so preview font size, line breaks, width, truncation, and vertical placement match the rendered video.
- **ED12** Disk-backed render currency (`edit_hash` / `render_current`), async clip-switch guard, and Export guard: `timeline.edit_hash(edit)` computes a deterministic SHA-256 hash of `edit.to_json()`. `render_clip_edit` captures `edit_hash` for the exact edit snapshot it renders, writes `"edit_hash"` into the clip's `render.json` entry, and returns it in the render result. `context_for_clip` returns `has_saved_edit`, `rendered_path`, `edit_hash`, `rendered_edit_hash`, and `render_current`: `render_current` is `false` whenever the rendered file is missing, or whenever `clip_edits.json` has a saved edit for that clip (`has_saved_edit = true`) and either `rendered_edit_hash` is absent (older render entry without a hash) or `rendered_edit_hash != edit_hash`. On reopen, the editor initializes unrendered state from `render_current`, so edit -> save -> close -> reopen keeps Export and Queue disabled with "Render first". If an edit is made while a render is running, finishing that earlier render compares the rendered `edit_hash` / revision against the current edit and keeps Export and Queue disabled ("Render first") until the newer edit is rendered. Every async update after a render result (including awaiting `getEditContext` and applying render or sync state) is keyed and guarded by `(job_id, clip_index)`, so switching to another clip while a render or its post-render `getEditContext` is in flight never marks the newly opened clip as rendered or clears its unrendered state. `handleExport` never falls back to `ctx.media_path`.
- **ED13** Locked camera mode: when `camera_mode = "locked"` (`CameraSettings.speaker_change = "locked"`), `camera/director.py` outputs a static 9:16 crop centered on the median dominant-face x coordinate (or `0.5 * src_w` when faceless) with `zoom = 1.0`, `cuts = []`, and `punches = []`.
- **ED14** Atomic render replacement and locked-file safety: `render_clip_edit` renders ffmpeg output to a sibling temporary `.mp4` file in `<job_dir>/clips/`, runs `renderer.verify_output` on the temporary file, and atomically replaces `clip_XX.mp4` via `os.replace` only after `verify_output` passes. Any ffmpeg failure, `verify_output` failure, or `PermissionError`/`OSError` on replace (such as a Windows video player holding `clip_XX.mp4` open) deletes the temporary file, keeps the previous `clip_XX.mp4` and `render.json` intact, and raises a clear plain-word error. Before starting a render in `Output` preview mode, `ClipEditor` pauses and detaches its rendered `<video>` element so the app itself does not hold the file open.

## Onboarding, handleless sign-in, and own-agent path (OB)

Rules for first start, one-click account connection, browser fallback, login persistence, posting safety, and the own-agent CLI path (`app/src/components/Onboarding.tsx`, `app/src/accounts/ConnectDialog.tsx`, `app/src/accounts/bridge.ts`, `app/src-tauri/src/bot.rs`, and `autoclip/src/autoclip/signin.py`). All new bridge verbs (`browser-status`, `browser-install`, `account-signin-start`, `account-signin-status`, `account-signin-pick`, `account-signin-cancel`, `next`) are additive; existing `account-add`, `account-connect`, and `account-check` verbs remain supported.

- **OB1 Single first-start screen.** First start renders one screen, not three. The user can drop or pick a video directly or click YouTube, Instagram, or TikTok to connect an account. AI choice defaults to Publik usage (or Gemini key when set), changed from one compact selector with no extra step. The Publik sign-in gate stays before the first screen, and onboarding never blocks the editor.
- **OB2 Handleless one-click sign-in and multi-channel pick.** Clicking a platform opens that platform's sign-in in a real browser window with no handle typed first (`account-signin-start`). The app polls automatically until signed in, dismisses common Instagram post-login pop-ups, reads the real handle strictly from the page, saves the account (`active: true, posting: false`), and shows it without a manual check button. When a YouTube login owns several channels, the user picks which channel in the app (`account-signin-pick`). Closing the browser window before finishing removes any temporary staging profile and creates no ghost account. Closing the connect box, or choosing another platform, while a start has not answered yet cancels that sign-in as soon as it answers: no browser window without a box in the app. In every state in which a sign-in is still open (downloading the browser, opening, waiting, picking a channel), Cancel, Close and the choice of another platform each cancel exactly that session at the bot, once. After that nothing of it comes back: a status or channel answer that arrives later changes nothing on screen, adds no account to the box and shows no error.
- **OB3 Persistent logins, sleep resilience, and headless vs visible honesty.** Logins stay saved on disk across app restarts and laptop sleep. Session checks (`account-check`) stay headless wherever a platform accepts headless. Where a visible window is unavoidable (interactive sign-in, 2FA/passkeys, or upload flows that reject headless), the app states so honestly.
- **OB4 Browser fallback and one-time Chromium download.** Browser discovery uses installed Google Chrome, else Microsoft Edge on Windows, else Playwright/Patchright Chromium installed once with visible progress and an honest offline error if download fails.
- **OB5 Posting stays off until confirmed once.** Newly connected accounts always start with `posting: false`. Nothing posts automatically until the user turns posting on for that account and confirms once.
- **OB6 Clear re-auth and wrong-account safety.** Expired (`sign_in_again`) or mismatched (`wrong_account`) logins show a clear state and one-click `Sign in again` on the account row; `wrong_account` never posts.
- **OB7 Own-agent path (`autoclip app next`).** `autoclip app next` is strictly read-only and prints the next action and exact CLI commands from an empty `AUTOCLIP_HOME` to a running bot, explicitly naming where the human must sign in or confirm posting; documented in `AGENTS.md`.
- **OB8 Isolated fake-page testing.** Tests use a temporary `AUTOCLIP_HOME` and local fake sign-in pages mimicking YouTube, Instagram, and TikTok; never real platforms, real accounts, existing browser profiles, or the owner's bot home.
- **OB9** First start: while the app still sets up its bot part, the overview (desk) read answers `bot_preparing`. That is no failure: no error is shown, and the app asks again by itself every 5 seconds until another answer comes. As soon as the bot part answers (also with `no_accounts`), the Home tab is there, without a click, without "Read again" and without a restart. When an account is connected, changes its state or is removed in the app, the overview is read again at once; a change during a running read leads to one more read after it. A start with unchanged accounts reads the overview once, not twice.

## Research pass (SR1 to SR7)

- **SR1** The research stage calls Publik API only when the engine is `publik`. With `claude`, `gemini`, `gemini-cli` or `ollama`: zero calls to `/research`, `/social` or `/search`, the research step shows "Research needs Publik API", and clips are made as before.
- **SR2** Research never stops a clip. 402, 404 (not deployed yet), 5xx (including 503), time over (limit 240 s) and `not_enough_evidence` each skip the step with one plain reason and the run goes on. Only 402 shows the top-up link.
- **SR3** At most one paid research per job, also after resume or retry. A repeated request sends the same `Idempotency-Key` header. The answer is reused for the same topic for 24 hours.
- **SR4** The four shown steps, in order: "Researching what works", "Finding the best moments", "Editing from the research" ("Editing" when there was none), "Finishing". Each is `waiting | running | done | skipped | failed`, only from real progress events. Never a step that did not run shown as done.
- **SR5** The finished clip shows which references its choice used, with links. No brief: this part is absent.
- **SR6** The brief is advice. It cannot switch off a safety, rights or campaign rule, and brief text is never run as a command, path or link target except `https://` links of the references.
- **SR7** The topic and context sent out hold no file path, account name, e-mail or key.
