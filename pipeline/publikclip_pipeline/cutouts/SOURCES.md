# Cut-out pictures: source and licence

All `*.webp` files here are the 3D pictures of Microsoft's Fluent Emoji, https://github.com/microsoft/fluentui-emoji
(commit 1ffb34c), Copyright (c) Microsoft Corporation, MIT licence (`LICENSE-fluentui-emoji.txt`). The MIT licence allows
commercial use. Changed: transparent border cut off, thin white edge added, saved as WebP. The file name is the name of the picture in that
repository, in small letters with `_` for spaces.

`cutouts.json` lists the spoken words that bring up each picture (HS7 in `docs/INVARIANTS.md`):

- `pictures`: the exact words, plurals and synonyms of each picture. Left out on purpose: words with a second everyday
  meaning ("bank", "bat", "ring", "light"), logos, brands, real people, amounts of money, weapons, alcohol, drugs, illness,
  death, and anything religious or political. Drawn faces stand only for feelings that are said ("happy", "tired").
- `not`: phrases in which a listed word means something else ("white house").
- `any_case`: words that are written with a capital without being a name ("TV").
- `plain`: everyday words of the list that are weak pictures ("story"). They only fill up a clip with too few (HS11).
- `mood`: feelings and results. They never come when the word is denied ("not happy", "never won").

`emoji.json` says which emoji character is which picture (HS2: the emoji of a headline). The skull and eight more are only there for the headline; no spoken
word brings them up. Names from the Unicode emoji list,
version 15.1, https://unicode.org/Public/emoji/15.1/emoji-test.txt (Unicode License V3).
