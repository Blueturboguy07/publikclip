"""Shopping vs sports default hashtags and accounts.yaml.example rules (TAG1 to TAG5).

Written from the TAG1 to TAG5 rules and existing public signatures before reading
the implementation bodies of niche.py or clip.py, then extended with additional
coverage for mutation testing without loosening any failing rule test:
  - TAG1: live shopping, haul, unboxing, or deals campaigns get default shopping
    hashtags and no sports hashtags (such as #sportsclips or #gamehighlights),
    even on an account whose niche text names sports.
  - TAG2: real sports campaigns (NBA, football, boxing, etc.) keep sports
    hashtags and get no shopping hashtags, even when the brief mentions a deal,
    a shop, or sneakers in passing.
  - TAG3: music, gaming, podcast, and interview campaigns keep the hashtags they
    had before, whatever shopping or sports word appears in the title or brief.
  - TAG4: required campaign hashtags are always in the caption, and the number
    of hashtags stays within the existing limit. Disclosure tags are the
    exception (EC4 in docs/INVARIANTS.md): when a campaign requires one or more
    of them, the caption holds exactly one in total.
  - TAG5: accounts.yaml.example loads with autoclip.config.load without error,
    and every YouTube account in it has a channel_id.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip, config, niche
from conftest import make_campaign

BANNED_TAGS = {"fyp", "reels", "explore"}

# D of EC4: three ways to say "this is an ad", compared without case.
DISCLOSURE_TAGS = {"ad", "advertisement", "sponsored"}

EXPLICIT_SPORTS_TAGS = {
    "sports",
    "sportsclips",
    "gamehighlights",
    "sportshighlights",
    "basketball",
    "football",
    "nba",
    "nfl",
    "boxing",
    "ufc",
    "mma",
    "baseball",
    "mlb",
    "soccer",
    "hockey",
    "nhl",
    "gameday",
    "touchdown",
    "playoffs",
}

SHOPPING_STEMS = (
    "shop",
    "deal",
    "haul",
    "unbox",
    "commerce",
    "find",
    "buy",
    "sale",
    "steal",
    "drop",
    "retail",
    "product",
    "bargain",
    "merch",
    "store",
    "cart",
    "live",
    "thrift",
    "musthave",
    "gadget",
    "promo",
    "discount",
    "save",
    "saving",
    "order",
    "pack",
    "mystery",
    "box",
    "auction",
    "collect",
)

PLATFORMS = ("instagram", "youtube", "tiktok")

HYP_SETTINGS = dict(
    max_examples=80,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)


def norm_tags(tags) -> list[str]:
    return [t.lstrip("#").lower() for t in tags]


def inline_tags(caption: str) -> list[str]:
    return [t.lower() for t in re.findall(r"#(\w+)", caption or "")]


def ec4_tags(required_tags) -> tuple[set[str], list[str]]:
    """(tags the caption must hold, disclosure tags it may hold) for a campaign's required tags. EC4: of the listed
    disclosure tags the caption holds exactly one, #ad if it is among them, else the first one listed."""
    listed = [t for t in norm_tags(required_tags) if t in DISCLOSURE_TAGS]
    pick = (["ad"] if "ad" in listed else listed)[:1]
    return (set(norm_tags(required_tags)) - DISCLOSURE_TAGS) | set(pick), pick


def assert_one_disclosure(out: dict, pick: list[str]) -> None:
    """Every paid caption starts with its ad label (#ad or the EC4 picked disclosure tag),
    which appears exactly once in both hashtags and inline caption tags, with no other disclosure tag."""
    expected = pick if pick else ["ad"]
    label = expected[0]
    first_line = (out["caption"] or "").splitlines()[0]
    assert first_line.lower().startswith(f"#{label} ") or first_line.lower() == f"#{label}", out
    for tags in (norm_tags(out["hashtags"]), inline_tags(out["caption"])):
        assert [t for t in tags if t in DISCLOSURE_TAGS] == expected, out


def all_out_tags(out: dict) -> set[str]:
    return set(norm_tags(out["hashtags"])) | set(inline_tags(out["caption"]))


def sports_tag_set() -> set[str]:
    return EXPLICIT_SPORTS_TAGS | set(norm_tags(niche.DEFAULT_TAGS["sports"]))


def shopping_tag_set() -> set[str]:
    return set(norm_tags(niche.SHOPPING_TAGS))


def topical_tags(out: dict, campaign) -> set[str]:
    req = set(norm_tags(campaign.required_tags))
    return all_out_tags(out) - req - DISCLOSURE_TAGS


def has_shopping_stem(tag_name: str) -> bool:
    return any(stem in tag_name for stem in SHOPPING_STEMS)


def make_camp(title: str, brief: str, *, kind: str = "clipping",
              required_tags: list[str] | None = None,
              required_mentions: list[str] | None = None,
              platforms: list[str] | None = None,
              score_factors: dict | None = None,
              source: str = "contentrewards"):
    plats = list(platforms or ["instagram", "youtube"])
    return make_campaign(
        source=source,
        title=title,
        brief_text=brief,
        kind=kind,
        platforms=plats,
        cpm_by_platform={p: 3.0 for p in plats},
        required_tags=[] if required_tags is None else list(required_tags),
        required_mentions=[] if required_mentions is None else list(required_mentions),
        score_factors={} if score_factors is None else dict(score_factors),
    )


# ---------------------------------------------------------------------------
# SHOPPING_TAGS contract sanity (non-tautological semantic check)
# ---------------------------------------------------------------------------
def test_tag1_shopping_tags_constant_is_valid_and_disjoint_from_sports():
    tags = list(niche.SHOPPING_TAGS)
    assert len(tags) >= 3, f"expected at least 3 shopping default tags, got {tags}"
    names = norm_tags(tags)
    assert len(names) == len(set(names)), f"duplicate tags in SHOPPING_TAGS: {tags}"
    for raw in tags:
        assert raw.startswith("#") and re.fullmatch(r"#[a-z0-9_]+", raw.lower()), raw
    assert not (set(names) & BANNED_TAGS), tags
    assert not (set(names) & sports_tag_set()), f"sports tag leaked into SHOPPING_TAGS: {tags}"
    shopping_like = [n for n in names if has_shopping_stem(n)]
    assert len(shopping_like) >= 3, f"SHOPPING_TAGS do not look like shopping tags: {tags}"


# ---------------------------------------------------------------------------
# TAG1: live shopping, haul, unboxing, or deals campaigns
# ---------------------------------------------------------------------------
SHOPPING_CASES = [
    (
        "live_shopping",
        "Whatnot Live Shopping Drops | $3 CPM",
        "Clip the best live shopping moments, flash auctions, and surprise drops on Whatnot.",
        "This live auction jumped from ten dollars to four hundred in five seconds",
    ),
    (
        "haul",
        "Spring Mega Haul Clipping Campaign",
        "Clip funny and shocking shopping haul videos where creators show off budget finds.",
        "She opened six bags and every single item was under ten dollars",
    ),
    (
        "unboxing",
        "Mystery Tech Box Unboxing Clips",
        "Clip dramatic unboxing reveals of mystery tech boxes and collector drops.",
        "Watch his face the second he lifts the lid on this mystery box",
    ),
    (
        "blind_box_unboxing",
        "Collectible Blind Box Unboxing Clips",
        "Clip dramatic unboxing reveals of mystery collector boxes and rare pulls.",
        "Watch her reaction the second the sealed box opens",
    ),
    (
        "deals",
        "Flash Deals & Clearance Finds Clips",
        "Clip shoppers scoring wild store deals, price drops, and clearance bargains.",
        "How did this shelf tag still scan for four dollars at checkout",
    ),
    (
        "palmstreet_live",
        "Palmstreet Live Shopping & Collector Auctions",
        "Clip sellers hosting live shopping streams with rare collectibles and giveaways.",
        "Everyone in chat panicked when the timer hit two seconds",
    ),
    (
        "tiktok_shop_deals",
        "Daily Deals & TikTok Shop Finds",
        "Clip quick product demos showing the biggest deals and flash discounts.",
        "Nobody thought this ten dollar kitchen gadget would actually work",
    ),
]

SPORTS_ACCOUNT_NICHES = [
    "sports",
    "sports and highlights",
    "NBA, football and sports clips",
    "live sports and game highlights",
    "sports & live shopping",
    "",
]


@pytest.mark.parametrize("label,title,brief,hook", SHOPPING_CASES)
@pytest.mark.parametrize("account_niche", SPORTS_ACCOUNT_NICHES)
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_tag1_shopping_campaign_gets_shopping_tags_and_no_sports_tags(
    label, title, brief, hook, account_niche, platform
):
    camp = make_camp(title, brief, required_tags=[])
    assert niche.is_shopping_campaign(camp) is True, (label, title)

    direct = norm_tags(niche.tags_for(account_niche, camp, hook))
    assert direct, (label, account_niche)
    assert set(direct) & shopping_tag_set(), f"expected shopping tags, got {direct}"
    assert not (set(direct) & sports_tag_set()), f"sports tag leaked for {label}: {direct}"
    assert "sportsclips" not in direct and "gamehighlights" not in direct

    out = clip.build_caption(camp, hook, [], platform, niche=account_niche)
    tags = all_out_tags(out)
    assert tags & shopping_tag_set(), f"build_caption missing shopping defaults: {out}"
    assert not (tags & sports_tag_set()), f"sports tag in build_caption for {label}: {out}"
    assert "sportsclips" not in tags and "gamehighlights" not in tags


@pytest.mark.parametrize("account_niche", ["sports", "sports and game highlights"])
@pytest.mark.parametrize("partial_tags", [
    ["#mysterybox"],
    ["#flashdeal", "#budgetfinds"],
    ["#fyp", "#reels", "#explore"],
])
def test_tag1_partial_or_banned_tags_top_up_with_shopping_never_sports(account_niche, partial_tags):
    camp = make_camp(
        "Whatnot Live Shopping & Unboxing",
        "Clip live shopping streams and mystery unboxing hauls for the best deals.",
        required_tags=["#whatnot"],
    )
    out = clip.build_caption(
        camp,
        "He pulled a sealed vintage box out of a twenty dollar auction",
        partial_tags,
        "instagram",
        niche=account_niche,
    )
    tags = all_out_tags(out)
    assert "whatnot" in tags
    assert tags & shopping_tag_set(), out
    assert not (tags & sports_tag_set()), out


def test_tag1_shopping_category_in_score_factors_drives_shopping_tags():
    camp = make_camp(
        "Creator Drops Clips",
        "Clip the best moments from weekly creator drops.",
        required_tags=[],
        score_factors={"inputs": {"category": "Live Shopping"}},
    )
    assert niche.is_shopping_campaign(camp) is True
    out = clip.build_caption(
        camp,
        "Everyone in chat tried to claim this drop first",
        [],
        "instagram",
        niche="sports",
    )
    tags = all_out_tags(out)
    assert tags & shopping_tag_set(), out
    assert not (tags & sports_tag_set()), out


def test_tag1_clip_text_and_niche_text_fallbacks_when_campaign_is_neutral_or_none():
    neutral = make_camp("Creator Moments", "Clip the funniest creator reactions.", required_tags=[])
    assert niche.is_shopping_campaign(None) is False
    assert niche.is_shopping_campaign(neutral) is False

    # Neutral campaign on a sports account, but clip hook is clearly live shopping.
    out_from_hook = clip.build_caption(
        neutral,
        "This whatnot live shopping unboxing haul sold out in four seconds",
        [],
        "instagram",
        niche="sports",
    )
    assert all_out_tags(out_from_hook) & shopping_tag_set(), out_from_hook
    assert not (all_out_tags(out_from_hook) & sports_tag_set()), out_from_hook

    # Neutral campaign on a general account with shopping hook still gets shopping tags.
    out_general_hook = clip.build_caption(
        neutral,
        "Crazy budget haul and mystery unboxing finds today",
        [],
        "youtube",
        niche="",
    )
    assert all_out_tags(out_general_hook) & shopping_tag_set(), out_general_hook

    # Account niche text mentioning live shopping more than sports when campaign is None.
    assert norm_tags(niche.tags_for("live shopping and shopping deals", None)) == norm_tags(niche.SHOPPING_TAGS)
    # Plain sports account with campaign=None stays on sports tags.
    assert norm_tags(niche.tags_for("sports", None)) == norm_tags(niche.DEFAULT_TAGS["sports"])


def test_tag1_caption_for_entry_uses_shopping_tags_on_normal_and_finished_edit_clips():
    camp = make_camp(
        "Whatnot Live Shopping Drops",
        "Clip live shopping auctions and mystery unboxing pulls.",
        required_tags=["#whatnot"],
    )
    normal_out = clip.caption_for_entry(
        {"layers": [], "hook_overlay": None},
        {"summary": "He opened a sealed box live on stream and froze"},
        camp,
        "instagram",
        niche="sports",
    )
    assert "whatnot" in all_out_tags(normal_out)
    assert all_out_tags(normal_out) & shopping_tag_set(), normal_out
    assert not (all_out_tags(normal_out) & sports_tag_set()), normal_out

    finished_out = clip.caption_for_entry(
        {
            "finished_edit": True,
            "layers": [],
            "hook_overlay": {"text": "HE PULLED THE RAREST CARD ON STREAM"},
        },
        {"summary": "Auction clip"},
        camp,
        "youtube",
        niche="sports",
    )
    assert "whatnot" in all_out_tags(finished_out)
    assert all_out_tags(finished_out) & shopping_tag_set(), finished_out
    assert not (all_out_tags(finished_out) & sports_tag_set()), finished_out


def test_tag1_title_weighs_more_than_single_brief_word_for_shopping_vs_sports():
    # Single shopping signal in the title still beats one passing sports word in the brief.
    camp = make_camp(
        "Whatnot Live Drops",
        "Clip surprise mystery boxes even when collectors pull an NBA jersey.",
        required_tags=[],
    )
    assert niche.is_shopping_campaign(camp) is True
    out = clip.build_caption(
        camp,
        "Wait until he cuts the seal on the final box",
        [],
        "instagram",
        niche="sports",
    )
    assert all_out_tags(out) & shopping_tag_set(), out
    assert not (all_out_tags(out) & sports_tag_set()), out


def test_tag1_candidate_tag_signal_in_build_caption_tops_up_with_shopping_defaults():
    # Neutral campaign and neutral hook on a sports account, but candidate tag names unboxing.
    neutral = make_camp("Creator Moments", "Clip the best creator reactions.", required_tags=[])
    out = clip.build_caption(
        neutral,
        "Wait until he lifts the lid on the table",
        ["#unboxing"],
        "instagram",
        niche="sports",
    )
    assert all_out_tags(out) & shopping_tag_set(), out
    assert not (all_out_tags(out) & sports_tag_set()), out


def test_tag2_general_lane_sports_campaign_stops_before_shopping_hook_or_niche():
    # Campaign uses a sports-only signal ("gameday") while campaign_lane stays general;
    # a shopping word in the hook or niche text must not flip it to shopping tags.
    camp = make_camp(
        "Friday Gameday Clips",
        "Clip the loudest stadium gameday moments from kickoff to the final whistle.",
        required_tags=[],
    )
    assert niche.is_shopping_campaign(camp) is False
    out = clip.build_caption(
        camp,
        "Fans showed off fresh sneakers and flash deals outside the gate",
        [],
        "youtube",
        niche="deals",
    )
    assert not (all_out_tags(out) & shopping_tag_set()), out


# ---------------------------------------------------------------------------
# TAG2: real sports campaigns (including deal / shop / sneakers in passing)
# ---------------------------------------------------------------------------
SPORTS_CASES = [
    (
        "nba_pure",
        "NBA Playoff Buzzer Beaters Clipping",
        "Clip the wildest NBA fourth quarter dunks, ankle breakers, and buzzer beaters.",
        "He drained the game winner from three steps behind the arc",
    ),
    (
        "football_pure",
        "NFL Sunday Touchdown Highlights",
        "Clip explosive football touchdowns, one-handed catches, and defensive stops.",
        "How did he keep both feet in bounds on that corner fade",
    ),
    (
        "boxing_pure",
        "Championship Boxing Knockout Clips",
        "Clip heavy boxing knockouts, ring walks, and corner reactions.",
        "One short left hook ended the bout in the third round",
    ),
    (
        "nba_deal_in_passing",
        "NBA Trade Deadline & Game Highlights",
        "Clip NBA highlights and arena reactions after the blockbuster trade deal sent the All-Star guard west.",
        "First game after the trade and he drops forty two points",
    ),
    (
        "nfl_endorsement_deal",
        "NFL Rookie Quarterback Highlights",
        "Clip touchdown throws from the rookie QB who just signed a five-year endorsement deal with a major brand.",
        "Third and eighteen and he threads the needle between two safeties",
    ),
    (
        "boxing_merch_shop_in_passing",
        "Heavyweight Boxing Sparring & Fight Night",
        "Clip intense boxing knockouts and locker room speeches. Link the gym merch shop only if a viewer asks.",
        "His trainer called that uppercut ten seconds before it landed",
    ),
    (
        "nba_sneakers_in_passing",
        "NBA Tunnel Walk & Court Highlights",
        "Clip huge NBA dunks, blocks, and players arriving in custom sneakers before tip-off.",
        "He wore brand new sneakers and still posterized the seven footer",
    ),
    (
        "football_all_three_in_passing",
        "College Football Saturday Highlights",
        "Clip overtime touchdowns and crowd storms. Ignore any sideline mention of a NIL deal, team shop, or cleats and sneakers.",
        "Goal line stand with four seconds left on the clock",
    ),
    (
        "mma_ufc_deal",
        "UFC Main Event Fight Clips",
        "Clip championship MMA knockouts and octagon submissions. The fighter spoke about his new contract deal at the presser.",
        "That spinning back kick echoed through the whole arena",
    ),
    (
        "baseball_shop_passing",
        "MLB Home Run & Trick Play Highlights",
        "Clip ninth inning baseball walk-offs and diving catches. Fans lined up outside the ballpark team shop before first pitch.",
        "Walk off grand slam with two outs in the bottom of the ninth",
    ),
]


@pytest.mark.parametrize("label,title,brief,hook", SPORTS_CASES)
@pytest.mark.parametrize("account_niche", ["sports", "sports and highlights", "NBA and football clips"])
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_tag2_real_sports_campaign_keeps_sports_tags_and_no_shopping_tags(
    label, title, brief, hook, account_niche, platform
):
    camp = make_camp(title, brief, required_tags=[])
    assert niche.is_shopping_campaign(camp) is False, (label, title)

    expected_sports = set(norm_tags(niche.DEFAULT_TAGS["sports"]))
    direct = norm_tags(niche.tags_for(account_niche, camp, hook))
    assert set(direct) & expected_sports, f"expected sports tags for {label}, got {direct}"
    assert not (set(direct) & shopping_tag_set()), f"shopping tag leaked for {label}: {direct}"

    out = clip.build_caption(camp, hook, [], platform, niche=account_niche)
    tags = all_out_tags(out)
    assert tags & expected_sports, f"sports default tags missing for {label}: {out}"
    assert not (tags & shopping_tag_set()), f"shopping tag in build_caption for {label}: {out}"


def test_tag2_sports_campaign_with_passing_words_gets_no_shopping_tags_even_on_empty_niche():
    camp = make_camp(
        "NBA Playoff Highlights & Tunnel Fits",
        "Clip NBA dunks and fourth quarter comebacks. Players show off sneakers and talk about their contract deal and team shop.",
        required_tags=[],
    )
    assert niche.is_shopping_campaign(camp) is False
    out = clip.build_caption(
        camp,
        "He crossed two defenders and hit the fadeaway at the buzzer",
        [],
        "instagram",
        niche="",
    )
    tags = all_out_tags(out)
    assert not (tags & shopping_tag_set()), out
    assert tags & set(norm_tags(niche.DEFAULT_TAGS["sports"])), out


def test_tag2_deals_with_phrase_is_not_treated_as_shopping():
    camp = make_camp(
        "Coach Pressure Moments",
        "Clip how the head coach deals with late-game pressure and media questions.",
        required_tags=[],
    )
    assert niche.is_shopping_campaign(camp) is False
    out = clip.build_caption(
        camp,
        "Watch how he deals with the toughest fourth quarter call of the year",
        [],
        "instagram",
        niche="sports",
    )
    tags = all_out_tags(out)
    assert not (tags & shopping_tag_set()), out
    assert tags & set(norm_tags(niche.DEFAULT_TAGS["sports"])), out


def test_tag2_general_account_with_sports_campaign_and_shopping_hook_does_not_get_shopping_tags():
    camp = make_camp(
        "NFL Highlights",
        "Clip fourth quarter football interceptions and sidelines.",
        required_tags=[],
    )
    # Even on an empty account niche, a sports campaign never falls through to shopping defaults from hook noise.
    out = clip.build_caption(
        camp,
        "He wore fresh sneakers to the stadium and caught the winning pass",
        [],
        "youtube",
        niche="",
    )
    tags = all_out_tags(out)
    assert not (tags & shopping_tag_set()), out
    assert tags & set(norm_tags(niche.DEFAULT_TAGS["sports"])), out


def test_tag2_nba_highlights_mentioning_sneakers_and_shoe_deals_keeps_sports_tags():
    camp = make_camp(
        "NBA Highlights",
        "Clip buzzer beaters and ankle breakers. Players often wear custom sneakers and mention shoe deals.",
        required_tags=[],
    )
    assert niche.is_shopping_campaign(camp) is False
    out = clip.build_caption(
        camp,
        "He wore brand new sneakers and still hit the game winner",
        [],
        "instagram",
        niche="sports",
    )
    tags = all_out_tags(out)
    assert tags & set(norm_tags(niche.DEFAULT_TAGS["sports"])), out
    assert not (tags & shopping_tag_set()), out


# ---------------------------------------------------------------------------
# TAG3: music, gaming, podcast, and interview campaigns keep prior hashtags
# ---------------------------------------------------------------------------
TAG3_CASES = [
    (
        "music_kind_music",
        "music",
        "music",
        make_camp(
            "Nova Wolf Official Music Video",
            "Clip the chorus and live vocal moments from Nova Wolf's new song.",
            kind="music",
        ),
        make_camp(
            "Nova Wolf Live Shopping Haul & NBA Halftime Music Video",
            "Clip the song chorus filmed during a sneaker unboxing haul, flash deals drop, and boxing ring walk.",
            kind="music",
        ),
        "The chorus drop everyone keeps replaying",
    ),
    (
        "music_clipping",
        "music",
        "music and podcasts",
        make_camp(
            "Ella Langley New Single & Live Concert Clips",
            "Clip the acoustic duet, live concert vocals, and music video moments.",
            kind="clipping",
        ),
        make_camp(
            "Ella Langley Song Clips: Thrift Shop Haul & Football Stadium Show",
            "Clip the new single and concert vocals, even when fans show merch unboxing deals and NBA jerseys.",
            kind="clipping",
        ),
        "That high note silenced the whole amphitheater",
    ),
    (
        "gaming_roblox",
        "gaming",
        "gaming and esports",
        make_camp(
            "PLAY3 Roblox Gameplay Clips",
            "Clip clutch Roblox gameplay, funny fails, and big wins from the streamer.",
            kind="clipping",
        ),
        make_camp(
            "Roblox Loot Unboxing Haul & Item Shop Deals Gameplay",
            "Clip clutch Roblox gameplay, mystery crate unboxing hauls, flash shop deals, and NBA 2K esports wins.",
            kind="clipping",
        ),
        "He clutched the final round with one health point left",
    ),
    (
        "gaming_app_promo",
        "gaming",
        "gaming",
        make_camp(
            "Tungle Mobile Game Launch Clips",
            "Clip boss fights, level ups, and intense gameplay wins from Tungle.",
            kind="app_promo",
        ),
        make_camp(
            "Tungle Live Shopping Drops & Boxing Arena Mini-Game Gameplay",
            "Clip mobile game boss fights, live shopping skin deals, and football tournament gameplay.",
            kind="app_promo",
        ),
        "Nobody beat this boss without losing a life until now",
    ),
    (
        "podcast_founders",
        "podcasts",
        "podcasts",
        make_camp(
            "The Daily Founders Podcast Clipping",
            "Clip the sharpest founder stories and hot takes from episodes of the podcast.",
            kind="clipping",
        ),
        make_camp(
            "Founders Podcast: Live Shopping, Unboxing Hauls & NBA Deals",
            "Clip podcast episodes where guests break down live shopping startups, TikTok Shop deals, and NFL contracts.",
            kind="clipping",
        ),
        "He explained why most founders price their product completely wrong",
    ),
    (
        "interview_creator",
        "podcasts",
        "interviews and podcasts",
        make_camp(
            "Deep Dive Sit-Down Interview Clips",
            "Clip candid sit-down interview answers and unexpected stories from guests.",
            kind="clipping",
        ),
        make_camp(
            "Sit-Down Interview: Inside Live Shopping Hauls, Unboxing Deals & Boxing Paydays",
            "Clip the guest interview discussing live shopping auctions, unboxing deals, and heavyweight boxing money.",
            kind="clipping",
        ),
        "The host asked one follow-up question and the guest paused for ten seconds",
    ),
]


@pytest.mark.parametrize("label,lane_hint,account_niche,clean_camp,noisy_camp,hook", TAG3_CASES)
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_tag3_non_shopping_lanes_keep_previous_hashtags_despite_shopping_or_sports_words(
    label, lane_hint, account_niche, clean_camp, noisy_camp, hook, platform
):
    assert niche.is_shopping_campaign(noisy_camp) is False, label

    for ntext in (account_niche, ""):
        clean_direct = niche.tags_for(ntext, clean_camp, hook)
        noisy_direct = niche.tags_for(ntext, noisy_camp, hook)
        assert noisy_direct == clean_direct, (
            f"TAG3 mismatch for {label} (niche={ntext!r}): expected {clean_direct}, got {noisy_direct}"
        )
        noisy_set = set(norm_tags(noisy_direct))
        assert not (noisy_set & shopping_tag_set()), (label, ntext, noisy_direct)
        assert not (noisy_set & sports_tag_set()), (label, ntext, noisy_direct)

    clean_out = clip.build_caption(clean_camp, hook, [], platform, niche=account_niche)
    noisy_out = clip.build_caption(noisy_camp, hook, [], platform, niche=account_niche)
    assert noisy_out["hashtags"] == clean_out["hashtags"], (
        f"TAG3 build_caption mismatch for {label} ({platform}): "
        f"expected {clean_out['hashtags']}, got {noisy_out['hashtags']}"
    )
    tags = all_out_tags(noisy_out)
    assert not (tags & shopping_tag_set()), (label, noisy_out)
    assert not (tags & sports_tag_set()), (label, noisy_out)


# ---------------------------------------------------------------------------
# TAG4: required hashtags always in caption, total stays within existing limit
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("camp,account_niche,hook", [
    (
        make_camp(
            "Whatnot Live Shopping Drops",
            "Clip live shopping auctions, mystery unboxing, and flash deals.",
            required_tags=["#whatnot", "#ad"],
        ),
        "sports and highlights",
        "This auction ended in three seconds flat",
    ),
    (
        make_camp(
            "NBA Playoff Highlights",
            "Clip NBA dunks and fourth quarter buzzer beaters even if sneakers or a deal come up.",
            required_tags=["nbaclips", "#sponsored"],
        ),
        "sports",
        "Deep three from the logo at the buzzer",
    ),
    (
        make_camp(
            "Founders Podcast on Live Shopping & Boxing Deals",
            "Clip podcast stories about retail deals and sports contracts.",
            required_tags=["#founderspod", "#partner", "#ad"],
        ),
        "podcasts",
        "He walked away from a ten million dollar offer",
    ),
    (
        make_camp(
            "Roblox Loot Unboxing Gameplay",
            "Clip clutch gaming moments and item shop unboxing hauls.",
            required_tags=["#play3", "#roblox", "#ad", "#sponsored"],
        ),
        "gaming and esports",
        "One hp clutch to take the entire lobby",
    ),
])
@pytest.mark.parametrize("candidate_tags", [
    [],
    ["#custom"],
    ["#fyp", "#reels", "#explore"],
    ["#one", "#two", "#three", "#four", "#five", "#six", "#seven"],
])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_tag4_required_tags_always_present_and_hashtag_count_within_limit(
    camp, account_niche, hook, candidate_tags, platform
):
    out = clip.build_caption(camp, hook, candidate_tags, platform, niche=account_niche)
    req, pick = ec4_tags(camp.required_tags)
    out_list_names = norm_tags(out["hashtags"])
    out_inline = set(inline_tags(out["caption"]))

    # Required tags appear in both hashtags list and caption body.
    assert req <= set(out_list_names), f"missing required tags in hashtags: {out}"
    assert req <= out_inline, f"missing required tags in caption text: {out}"
    assert_one_disclosure(out, pick)

    # No duplicates, no banned tags, no em dash.
    assert len(out_list_names) == len(set(out_list_names)), out["hashtags"]
    assert not (set(out_list_names) & BANNED_TAGS), out["hashtags"]
    em_dash = chr(0x2014)
    assert em_dash not in out["caption"] and em_dash not in out["title"]

    # Topical tags obey the platform rules:
    # - YouTube and TikTok keep 3 to 5 topical tags not counting the ad label.
    # - Instagram keeps the whole hashtags list at 5 or fewer (counting the label and required tags),
    #   so 2 required tags + 1 ad label leaves 2 topical tags.
    label = pick[0] if pick else "ad"
    req_with_label = req | {label}
    topical = topical_tags(out, camp)
    if platform == "instagram":
        if len(req_with_label) <= 5:
            assert len(out["hashtags"]) <= 5, out["hashtags"]
        ig_room = max(0, 5 - len(req_with_label))
        assert min(3, ig_room) <= len(topical) <= ig_room, (
            f"instagram topical count out of {min(3, ig_room)}..{ig_room}: {topical} (out={out})"
        )
    else:
        assert 3 <= len(topical) <= 5, f"topical count out of 3..5: {topical} (out={out})"
        assert len(out["hashtags"]) <= len(req_with_label) + 5, out["hashtags"]


def test_tag4_zero_required_tags_keeps_total_between_three_and_five():
    camp = make_camp(
        "Collectible Blind Box Unboxing & Deals",
        "Clip unboxing reveals and flash shopping deals.",
        required_tags=[],
    )
    for platform in PLATFORMS:
        out = clip.build_caption(
            camp,
            "Wait until he opens the last box on the table",
            [],
            platform,
            niche="sports",
        )
        assert_one_disclosure(out, [])
        topical = topical_tags(out, camp)
        if platform == "instagram":
            assert len(out["hashtags"]) <= 5, (platform, out["hashtags"])
            assert 3 <= len(topical) <= 4, (platform, topical, out["hashtags"])
        else:
            assert 3 <= len(topical) <= 5, (platform, topical, out["hashtags"])
            assert len(out["hashtags"]) == len(topical) + 1, (platform, out["hashtags"])
        assert len(inline_tags(out["caption"])) == len(out["hashtags"]), out


# ---------------------------------------------------------------------------
# TAG5: accounts.yaml.example loads cleanly & every YouTube account has channel_id
# ---------------------------------------------------------------------------
def test_tag5_accounts_yaml_example_loads_and_every_youtube_account_has_channel_id(
    tmp_path, monkeypatch
):
    example = Path(__file__).resolve().parents[1] / "accounts.yaml.example"
    assert example.is_file(), f"missing accounts.yaml.example at {example}"

    shutil.copyfile(example, tmp_path / "accounts.yaml")
    cfg = config.load(tmp_path)
    assert cfg.accounts, "accounts.yaml.example loaded zero accounts"

    yt_accounts = [a for a in cfg.accounts if a.platform == "youtube"]
    assert yt_accounts, "accounts.yaml.example has no YouTube account"
    for acc in yt_accounts:
        assert isinstance(acc.channel_id, str) and acc.channel_id.strip(), (
            f"YouTube account {acc.id!r} missing channel_id"
        )
        assert acc.channel_id.startswith("UC"), (
            f"YouTube account {acc.id!r} channel_id should be a UC... id, got {acc.channel_id!r}"
        )

    # Also verify loading via AUTOCLIP_HOME env var works identically.
    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path))
    cfg_env = config.load()
    yt_env = [a for a in cfg_env.accounts if a.platform == "youtube"]
    assert [(a.id, a.channel_id) for a in yt_env] == [(a.id, a.channel_id) for a in yt_accounts]


# ---------------------------------------------------------------------------
# Hypothesis property tests (fixed seed) for TAG1 to TAG4
# ---------------------------------------------------------------------------
SHOPPING_SIGNALS = st.sampled_from([
    "live shopping",
    "shopping haul",
    "mystery unboxing",
    "flash deals",
    "clearance deals",
    "mega haul",
    "unboxing drops",
    "Whatnot live shopping",
    "TikTok Shop deals",
    "budget haul",
])

SHOPPING_PRODUCTS = st.sampled_from([
    "vintage collectibles",
    "mystery gadget boxes",
    "beauty bundles",
    "thrift finds",
    "kitchen organizers",
    "collector cards",
    "home decor steals",
])

SPORTS_NICHES_ST = st.sampled_from([
    "sports",
    "sports clips",
    "sports and highlights",
    "NBA and football",
    "boxing and sports highlights",
    "sports & live shopping",
    "",
])

PLATFORM_ST = st.sampled_from(["instagram", "youtube", "tiktok"])

EXTRA_TAG_ST = st.lists(
    st.sampled_from(["#viral", "#fyp", "#reels", "#explore", "#daily", "#mustsee", "#trending", "#clips"]),
    min_size=0,
    max_size=4,
)


@seed(20261222)
@settings(**HYP_SETTINGS)
@given(
    signal=SHOPPING_SIGNALS,
    product=SHOPPING_PRODUCTS,
    account_niche=SPORTS_NICHES_ST,
    platform=PLATFORM_ST,
    in_title=st.booleans(),
)
def test_property_tag1_shopping_campaigns_get_shopping_tags_and_no_sports_tags(
    signal, product, account_niche, platform, in_title
):
    title = f"{signal.title()} {product.title()} Clips" if in_title else f"Creator {product.title()} Drops"
    brief = (
        f"Clip the best {product} moments for this campaign."
        if in_title
        else f"Clip the best {signal} moments featuring {product} and huge savings."
    )
    hook = f"Nobody expected this {product} reveal to go this fast"
    camp = make_camp(title, brief, required_tags=[])

    assert niche.is_shopping_campaign(camp) is True, (title, brief)
    out = clip.build_caption(camp, hook, [], platform, niche=account_niche)
    tags = all_out_tags(out)
    assert tags & shopping_tag_set(), (title, brief, account_niche, out)
    assert not (tags & sports_tag_set()), (title, brief, account_niche, out)
    assert "sportsclips" not in tags and "gamehighlights" not in tags


SPORTS_LEAGUES = st.sampled_from([
    ("NBA", "dunks and buzzer beaters"),
    ("NFL football", "fourth quarter touchdowns and interceptions"),
    ("Heavyweight boxing", "ring knockouts and uppercuts"),
    ("UFC MMA", "octagon knockouts and submissions"),
    ("MLB baseball", "ninth inning home runs and diving catches"),
    ("College basketball", "March Madness overtime shots"),
    ("Premier League soccer", "top corner free kicks and saves"),
])

PASSING_SHOPPING_PHRASES = st.sampled_from([
    "",
    "The player just signed a massive contract deal.",
    "Fans can visit the team merch shop after the game.",
    "Players walked in wearing custom sneakers before tip-off.",
    "Mention the trade deal, arena shop, or game-worn sneakers only in passing.",
    "Even with the brand deal and limited sneakers, keep clips focused on game action.",
])


@seed(20261222)
@settings(**HYP_SETTINGS)
@given(
    sport=SPORTS_LEAGUES,
    passing=PASSING_SHOPPING_PHRASES,
    account_niche=st.sampled_from(["sports", "sports and highlights", "NBA and football"]),
    platform=PLATFORM_ST,
)
def test_property_tag2_sports_campaigns_keep_sports_tags_and_no_shopping_tags(
    sport, passing, account_niche, platform
):
    league, action = sport
    title = f"{league} Game Highlights Clipping"
    brief = f"Clip the wildest {league} {action}. {passing}".strip()
    hook = f"That {league} finish had the entire arena on its feet"
    camp = make_camp(title, brief, required_tags=[])

    assert niche.is_shopping_campaign(camp) is False, (title, brief)
    out = clip.build_caption(camp, hook, [], platform, niche=account_niche)
    tags = all_out_tags(out)
    assert tags & set(norm_tags(niche.DEFAULT_TAGS["sports"])), (title, brief, out)
    assert not (tags & shopping_tag_set()), (title, brief, out)


NON_SHOPPING_LANES = st.sampled_from([
    (
        "music",
        "music",
        "music",
        "Aria Lane Official Music Video",
        "Clip the chorus and vocal run from Aria Lane's new song.",
        "Wait for the vocal run right after the beat drops",
    ),
    (
        "gaming",
        "clipping",
        "gaming and esports",
        "Apex Legends Ranked Gameplay Clips",
        "Clip clutch gaming wins, funny fails, and esports highlights.",
        "He wiped the final squad with zero shields left",
    ),
    (
        "podcast",
        "clipping",
        "podcasts",
        "Late Night Builders Podcast Clips",
        "Clip the best podcast discussions and founder stories.",
        "He admitted the mistake that cost them half their users",
    ),
    (
        "interview",
        "clipping",
        "interviews and podcasts",
        "Creator Sit-Down Interview Clips",
        "Clip honest interview answers and behind-the-scenes stories.",
        "She paused for five seconds before giving the real answer",
    ),
])

NOISE_WORDS = st.sampled_from([
    "live shopping",
    "unboxing haul",
    "flash deals",
    "sneakers and shop deals",
    "NBA playoffs",
    "football touchdowns",
    "boxing knockouts",
    "live shopping deals and NBA sneakers",
])


@seed(20261222)
@settings(**HYP_SETTINGS)
@given(
    lane_spec=NON_SHOPPING_LANES,
    noise=NOISE_WORDS,
    noise_in_title=st.booleans(),
    noise_in_brief=st.booleans(),
    platform=PLATFORM_ST,
)
def test_property_tag3_non_shopping_lanes_keep_prior_tags_despite_shopping_or_sports_words(
    lane_spec, noise, noise_in_title, noise_in_brief, platform
):
    label, kind, account_niche, base_title, base_brief, hook = lane_spec
    noisy_title = f"{base_title} ({noise})" if noise_in_title else base_title
    noisy_brief = f"{base_brief} Guest mentions {noise} during the clip." if noise_in_brief else base_brief

    clean_camp = make_camp(base_title, base_brief, kind=kind, required_tags=[])
    noisy_camp = make_camp(noisy_title, noisy_brief, kind=kind, required_tags=[])

    assert niche.is_shopping_campaign(noisy_camp) is False, (label, noisy_title, noisy_brief)
    assert niche.tags_for(account_niche, noisy_camp, hook) == niche.tags_for(account_niche, clean_camp, hook)

    clean_out = clip.build_caption(clean_camp, hook, [], platform, niche=account_niche)
    noisy_out = clip.build_caption(noisy_camp, hook, [], platform, niche=account_niche)
    assert noisy_out["hashtags"] == clean_out["hashtags"], (label, noise, noisy_out, clean_out)
    tags = all_out_tags(noisy_out)
    assert not (tags & shopping_tag_set()), (label, noise, noisy_out)
    assert not (tags & sports_tag_set()), (label, noise, noisy_out)


REQ_TAG_POOL = st.sampled_from([
    "#whatnot", "ad", "#sponsored", "acme", "#partner", "#nbaclips", "#play3", "novawolf", "#deals2026"
])


@seed(20261222)
@settings(**HYP_SETTINGS)
@given(
    campaign_mode=st.sampled_from(["shopping", "sports", "music", "gaming", "podcast"]),
    req_tags=st.lists(REQ_TAG_POOL, min_size=0, max_size=4, unique_by=lambda s: s.lstrip("#").lower()),
    cand_tags=EXTRA_TAG_ST,
    platform=PLATFORM_ST,
)
def test_property_tag4_required_tags_always_in_caption_and_within_limit(
    campaign_mode, req_tags, cand_tags, platform
):
    specs = {
        "shopping": (
            "Whatnot Live Shopping & Unboxing Deals",
            "Clip live shopping hauls and mystery unboxing deals.",
            "clipping",
            "sports",
            "This box went from five dollars to three hundred in seconds",
        ),
        "sports": (
            "NBA Playoff Game Highlights",
            "Clip NBA dunks and buzzer beaters, even if a deal or sneakers come up.",
            "clipping",
            "sports",
            "Game winning fadeaway with zero seconds on the clock",
        ),
        "music": (
            "Nova Wolf Music Video Clips",
            "Clip the chorus from Nova Wolf's new song and live performance.",
            "music",
            "music",
            "Everyone rewinds right when the chorus hits",
        ),
        "gaming": (
            "Roblox Clutch Gameplay Clips",
            "Clip funny Roblox gaming moments and esports wins.",
            "clipping",
            "gaming and esports",
            "Impossible clutch to win the final round",
        ),
        "podcast": (
            "Founders Daily Podcast Clips",
            "Clip sharp founder stories from episodes of the podcast.",
            "clipping",
            "podcasts",
            "The one lesson that saved the company in month six",
        ),
    }
    title, brief, kind, account_niche, hook = specs[campaign_mode]
    camp = make_camp(title, brief, kind=kind, required_tags=req_tags)

    out = clip.build_caption(camp, hook, cand_tags, platform, niche=account_niche)
    expected_req, pick = ec4_tags(req_tags)
    list_names = norm_tags(out["hashtags"])
    inline = set(inline_tags(out["caption"]))

    assert expected_req <= set(list_names), (req_tags, out)
    assert expected_req <= inline, (req_tags, out)
    assert_one_disclosure(out, pick)
    assert len(list_names) == len(set(list_names)), out["hashtags"]
    assert not (set(list_names) & BANNED_TAGS), out["hashtags"]

    label = pick[0] if pick else "ad"
    req_with_label = expected_req | {label}
    topical = topical_tags(out, camp)
    if platform == "instagram":
        if len(req_with_label) <= 5:
            assert len(out["hashtags"]) <= 5, out["hashtags"]
        ig_room = max(0, 5 - len(req_with_label))
        assert min(3, ig_room) <= len(topical) <= ig_room, (campaign_mode, req_tags, cand_tags, out)
    else:
        assert 3 <= len(topical) <= 5, (campaign_mode, req_tags, cand_tags, out)
        assert len(out["hashtags"]) <= len(req_with_label) + 5, out["hashtags"]
