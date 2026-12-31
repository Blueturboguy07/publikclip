"""Example tests for mild-word masking (MW1 to MW7) in the posting bot.

Derived strictly from rules MW1 to MW8 in autoclip/docs/INVARIANTS.md and public APIs.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from autoclip import clip as clip_mod, disclosure, mild_words, post as post_mod
from conftest import make_campaign
from exactkit import ec, post_until_tried
from unpaidkit import World, account

BOT_ROOT = Path(__file__).resolve().parents[2]
SHIP_ROOT = Path(__file__).resolve().parents[3]
ALL_PLATFORMS = ("instagram", "youtube", "tiktok")


def _git_common_parent(repo_root: Path) -> Path | None:
    import subprocess

    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            common = Path(res.stdout.strip())
            if not common.is_absolute():
                common = (repo_root / common).resolve()
            else:
                common = common.resolve()
            return common.parent.parent
    except Exception:
        pass
    return None


def _load_engine_mild_words():
    """Load the sibling engine mild_words module for MW7 agreement checks."""
    import os

    rel = Path("pipeline") / "publikclip_pipeline" / "mild_words.py"
    env_override = os.environ.get("PUBLIKCLIP_ENGINE_MILD_WORDS", "").strip()
    candidates: list[Path] = []
    if env_override:
        ep = Path(env_override)
        candidates.append(ep if ep.is_file() else ep / rel)

    roots: list[Path] = []
    for r in (SHIP_ROOT, BOT_ROOT.parent, _git_common_parent(BOT_ROOT), Path.home()):
        if r is not None and r.is_dir() and r not in roots:
            roots.append(r)

    preferred = ("app-all", "mild-tests-eng", "ship-rc", "publikclip-addon")
    for root in roots:
        for name in preferred:
            candidates.append(root / name / rel)
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and child.name not in preferred:
                    candidates.append(child / rel)
        except OSError:
            pass

    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_eng_mild_words_mw7", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    pytest.skip("sibling engine mild_words.py not present alongside bot checkout")


def _put_attempt(w: World, cid: str, platform: str) -> tuple[str, str]:
    acct = {"instagram": "ig1", "youtube": "yt1", "tiktok": "tt1"}[platform]
    key = f"{cid}:{acct}"
    w.conn.execute(
        "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?, 'pending')",
        (cid, acct, platform, key),
    )
    w.conn.commit()
    return acct, key


def _send(w: World, cid: str, platform: str, text: str, tags: list[str], title: str | None = None):
    acct, key = _put_attempt(w, cid, platform)
    path = w.rows("SELECT path FROM clips WHERE id=?", (cid,))[0][0]
    return post_mod.post(w.cfg, platform, acct, path, text, tags, title, key)


def _hashtags(text: str) -> list[str]:
    return [m.casefold() for m in re.findall(r"(?<!\w)#\w+", text)]


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    from autoclip.post import tiktok

    accounts = [account("ig1", "instagram"), account("yt1", "youtube"), account("tt1", "tiktok")]
    w = World(make_env, monkeypatch, tmp_path, accounts)
    monkeypatch.setattr(
        tiktok,
        "upload_video",
        lambda ctx, page, *, video_path, caption, mark_unknown, **_kw: w.site._upload(
            page, video_path, caption, None, mark_unknown
        ),
    )
    yield w
    w.conn.close()


# ---------------------------------------------------------------------------
# MW1 & MW2: Core bot mild_words masking, leetspeak, stretched, mask_swears=False
# ---------------------------------------------------------------------------

def test_mw1_mask_turned_off_still_masks_slurs_and_keeps_swears():
    sentence = "No fucking way these niggas pulled that shit off on stream"
    on = mild_words.mask_text(sentence, mask_swears=True)
    off = mild_words.mask_text(sentence, mask_swears=False)

    assert "fucking" not in on.lower() and "f**king" in on.lower()
    assert "niggas" not in on.lower() and "n****s" in on.lower()
    assert "shit" not in on.lower() and "sh*t" in on.lower()

    assert "niggas" not in off.lower() and "n****s" in off.lower()
    assert "fucking" in off
    assert "shit" in off


def test_mw2_leetspeak_stretched_mask_shape_timing_and_idempotence():
    exact_cases = [
        ("niggas", "n****s"),
        ("fuck", "f**k"),
        ("shit", "sh*t"),
        ("fuuuck", "f****k"),
        ("FUCK!", "F**K!"),
        ("Shit's", "Sh*t's"),
    ]
    for raw, exp in exact_cases:
        got = mild_words.mask_text(raw, mask_swears=True)
        assert got == exp, f"input={raw!r} expected={exp!r} actual={got!r}"
        assert mild_words.mask_text(got, mask_swears=True) == got

    for tok in ("fuuuck", "sh1t", "b1tch", "n1gga", "f4ggot", "a$$hole", "f@ggot", "c0cksucker"):
        got = mild_words.mask_text(tok, mask_swears=True)
        assert got != tok and "*" in got
        assert len(got) == len(tok)
        assert got[0] == tok[0]
        assert mild_words.mask_text(got, mask_swears=True) == got

    words = [
        {"word": "Chat", "start": 0.10, "end": 0.35},
        {"word": "fucking", "start": 0.36, "end": 0.72},
        {"word": "niggas", "start": 0.73, "end": 1.15},
    ]
    masked = mild_words.mask_words(words, mask_swears=True)
    assert len(masked) == len(words)
    assert [(w["start"], w["end"]) for w in masked] == [(w["start"], w["end"]) for w in words]
    assert [w["word"] for w in masked] == ["Chat", "f**king", "n****s"]


def test_mw1_hashtags_mask_swears_off_keeps_swears_masks_slurs():
    """MW1 inside hashtags: strong swears stay untouched when mask_swears=False (whole, underscore, camel), slurs stay masked; all masked when True."""
    swear_tags = [
        ("#fucking", "fucking"),
        ("#shit", "shit"),
        ("#bitch", "bitch"),
        ("#so_fucking_wild", "fucking"),
        ("#no_shit_bro", "shit"),
        ("#wild_bitch_energy", "bitch"),
        ("#SoFuckingWild", "fucking"),
        ("#NoShitBro", "shit"),
        ("#TotalBitchMove", "bitch"),
    ]
    slur_tags = [
        ("#nigga", "nigga"),
        ("#niggas", "niggas"),
        ("#faggot", "faggot"),
        ("#retard", "retard"),
        ("#so_nigga_wild", "nigga"),
        ("#no_faggot_zone", "faggot"),
        ("#real_retard_take", "retard"),
        ("#SoNiggaWild", "nigga"),
        ("#NoFaggotZone", "faggot"),
        ("#BigRetardTake", "retard"),
    ]

    # mask_swears=False: every strong-swear hashtag form stays completely untouched.
    for tag, raw in swear_tags:
        assert mild_words.mask_text(tag, mask_swears=False) == tag
        assert mild_words.mask_text(f"Watch {tag} now", mask_swears=False) == f"Watch {tag} now"
        assert mild_words.has_masked_word(tag, mask_swears=False) is False
        w_out = mild_words.mask_words([{"word": tag, "start": 0.0, "end": 0.4}], mask_swears=False)
        assert w_out[0]["word"] == tag

    # mask_swears=False: every slur hashtag form is STILL masked.
    for tag, raw in slur_tags:
        got = mild_words.mask_text(tag, mask_swears=False)
        assert got.startswith("#") and "*" in got and raw not in got.lower(), f"unmasked slur tag: {tag} -> {got!r}"
        got_line = mild_words.mask_text(f"Watch {tag} now", mask_swears=False)
        assert raw not in got_line.lower() and "*" in got_line
        assert mild_words.has_masked_word(tag, mask_swears=False) is True
        w_out = mild_words.mask_words([{"word": tag, "start": 0.0, "end": 0.4}], mask_swears=False)
        assert w_out[0]["word"] == got

    # Mixed hashtag with both strong swear and slur: mask_swears=False keeps swear and masks slur; True masks both.
    for mixed_tag, swear_part, slur_part in [
        ("#so_fucking_nigga_wild", "fucking", "nigga"),
        ("#SoFuckingNiggaWild", "fucking", "nigga"),
    ]:
        off = mild_words.mask_text(mixed_tag, mask_swears=False)
        assert off.startswith("#") and "*" in off
        assert swear_part in off.lower(), f"swear should stay untouched with mask_swears=False: {off!r}"
        assert slur_part not in off.lower(), f"slur must be masked with mask_swears=False: {off!r}"
        on = mild_words.mask_text(mixed_tag, mask_swears=True)
        assert on.startswith("#") and "*" in on
        assert swear_part not in on.lower() and slur_part not in on.lower()

    # mask_swears=True: ALL strong-swear and slur hashtags in all 3 forms are masked.
    for tag, raw in swear_tags + slur_tags:
        got = mild_words.mask_text(tag, mask_swears=True)
        assert got.startswith("#") and "*" in got and raw not in got.lower(), f"unmasked tag with mu=True: {tag} -> {got!r}"
        assert mild_words.has_masked_word(tag, mask_swears=True) is True
        w_out = mild_words.mask_words([{"word": tag, "start": 0.0, "end": 0.4}], mask_swears=True)
        assert w_out[0]["word"] == got


# ---------------------------------------------------------------------------
# MW3: Safe names, ordinary words, mild words, and protected spans
# ---------------------------------------------------------------------------

def test_mw3_safe_names_ordinary_words_and_protected_spans():
    safe = [
        "Dick Cheney",
        "Moby Dick",
        "Uncle Dick",
        "Dick Van Dyke",
        "magna cum laude",
        "Scunthorpe",
        "class",
        "assassin",
        "snigger",
        "niggle",
        "cocktail",
        "Essex",
        "raccoon",
        "shiitake",
        "Nigeria",
        "Niger",
        "damn hell crap",
    ]
    for s in safe:
        for mu in (True, False):
            assert mild_words.mask_text(s, mask_swears=mu) == s

    protected = (
        r"{\an8\fnAnton}https://fuck.example.com/shit "
        r"bitch@example.org @fuckingshow <span data-k='shit'>ok</span>\N "
        r"#FuckTheNoise Official Shit Show"
    )
    keep = ("#FuckTheNoise", "Official Shit Show")
    assert mild_words.mask_text(protected, mask_swears=True, keep_exact=keep) == protected


def test_mw3_keep_exact_hashtag_immediately_after_ass_newline():
    """MW3: both \\N and k in K are protected spans in P(t, K), even when adjacent."""
    raw = r"Line one\N#FuckTheNoise"
    got = mild_words.mask_text(raw, mask_swears=True, keep_exact=("#FuckTheNoise",))
    assert got == raw, f"input={raw!r} expected={raw!r} actual={got!r}"


def test_mw3_exact_campaign_phrase_multiple_occurrences_in_captions():
    """Rule 1 (MW3): multi-word exact campaign phrase stays verbatim on 2nd and 3rd occurrences in captions."""
    phrase = "Official Shit Show"
    keep = (phrase,)

    # Two occurrences spread over caption words with other swears and slurs in between.
    two_tokens = [
        "Welcome", "to", "Official", "Shit", "Show", "bro", "fucking",
        "crazy", "niggas", "watch", "Official", "Shit", "Show", "now!",
    ]
    two_words = [
        {"word": tok, "start": round(i * 0.25, 2), "end": round(i * 0.25 + 0.20, 2)}
        for i, tok in enumerate(two_tokens)
    ]
    out_two = mild_words.mask_words(two_words, mask_swears=True, keep_exact=keep)
    assert [w["word"] for w in out_two] == [
        "Welcome", "to", "Official", "Shit", "Show", "bro", "f**king",
        "crazy", "n****s", "watch", "Official", "Shit", "Show", "now!",
    ]
    assert [(w["start"], w["end"]) for w in out_two] == [(w["start"], w["end"]) for w in two_words]

    # Three occurrences spread over caption words, including case variation and trailing punctuation.
    three_tokens = [
        "Yo", "Official", "Shit", "Show", "is", "fucking", "live,",
        "official", "shit", "show", "for", "these", "niggas,",
        "Official", "Shit", "Show!", "bullshit",
    ]
    three_words = [
        {"word": tok, "start": round(i * 0.25, 2), "end": round(i * 0.25 + 0.20, 2)}
        for i, tok in enumerate(three_tokens)
    ]
    out_three = mild_words.mask_words(three_words, mask_swears=True, keep_exact=keep)
    assert [w["word"] for w in out_three] == [
        "Yo", "Official", "Shit", "Show", "is", "f**king", "live,",
        "official", "shit", "show", "for", "these", "n****s,",
        "Official", "Shit", "Show!", "bullsh*t",
    ]
    assert [(w["start"], w["end"]) for w in out_three] == [(w["start"], w["end"]) for w in three_words]

    # Also verify mask_text on 3 occurrences with other masked words in between.
    joined = " ".join(three_tokens)
    assert mild_words.mask_text(joined, mask_swears=True, keep_exact=keep) == " ".join(
        w["word"] for w in out_three
    )

    # Slur-bearing multi-word exact phrase also stays verbatim across 3 occurrences for both mu=True and mu=False.
    slur_phrase = "Real Nigga Hours"
    slur_tokens = [
        "Real", "Nigga", "Hours", "that", "nigga", "went",
        "Real", "Nigga", "Hours", "and", "faggot", "lost",
        "Real", "Nigga", "Hours",
    ]
    slur_words = [
        {"word": tok, "start": round(i * 0.2, 2), "end": round(i * 0.2 + 0.15, 2)}
        for i, tok in enumerate(slur_tokens)
    ]
    for mu in (True, False):
        got_s = mild_words.mask_words(slur_words, mask_swears=mu, keep_exact=(slur_phrase,))
        assert [w["word"] for w in got_s] == [
            "Real", "Nigga", "Hours", "that", "n****", "went",
            "Real", "Nigga", "Hours", "and", "f****t", "lost",
            "Real", "Nigga", "Hours",
        ]


def test_mw3_keep_exact_nested_song_title_and_inner_phrase_both_orders_once_and_repeated():
    """keep_exact (1a): real song title with swear + shorter inner phrase, in both orders, once and repeated."""
    song = "I Don't Give A Fuck"
    inner = "Give A Fuck"
    song2 = "Fuck Tha Police"
    inner2 = "Tha Police"

    for keep in ((song, inner), (inner, song)):
        once = f"Now playing {song}, that fucking beat is crazy shit bro nigga"
        got_once = mild_words.mask_text(once, mask_swears=True, keep_exact=keep)
        assert song in got_once, f"nested song title corrupted with keep={keep}: {got_once!r}"
        assert "fucking" not in got_once.lower() and "f**king" in got_once.lower()
        assert "shit" not in got_once.lower() and "sh*t" in got_once.lower()
        assert "nigga" not in got_once.lower() and "n****" in got_once.lower()

        rep = (
            f"Track one: {song}! Fucking fire. "
            f"Chorus says {inner}, bullshit haters, then {song} again, bitch!"
        )
        got_rep = mild_words.mask_text(rep, mask_swears=True, keep_exact=keep)
        assert got_rep.count(song) == 2, f"expected 2 full song titles with keep={keep}: {got_rep!r}"
        assert got_rep.count(inner) == 3, f"expected 3 inner phrase occurrences with keep={keep}: {got_rep!r}"
        assert "fucking" not in got_rep.lower() and "f**king" in got_rep.lower()
        assert "bullshit" not in got_rep.lower() and "bullsh*t" in got_rep.lower()
        assert "bitch" not in got_rep.lower() and "b***h" in got_rep.lower()

    inner_prefix = "Don't Give"
    for keep in ((song, inner_prefix), (inner_prefix, song)):
        text = f"Queue {song} now, fucking wild, repeat {inner_prefix} and {song}, shit!"
        got = mild_words.mask_text(text, mask_swears=True, keep_exact=keep)
        assert got.count(song) == 2, f"inner prefix shrunk outer span with keep={keep}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    for keep in ((song2, inner2), (inner2, song2)):
        text = f"Classic {song2}, fucking loud, replay {song2} and {inner2} now, shit!"
        got = mild_words.mask_text(text, mask_swears=True, keep_exact=keep)
        assert got.count(song2) == 2, f"outer prefix swear masked with keep={keep}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    got_wb = mild_words.mask_text("Say fuck here, not fucking or motherfucker!", mask_swears=True, keep_exact=("fuck",))
    assert "Say fuck here," in got_wb
    assert "fucking" not in got_wb.lower() and "motherfucker" not in got_wb.lower()


def test_mw3_keep_exact_partial_overlap_touching_and_inside_handle_link_hashtag():
    """keep_exact (1b): partly overlapping, touching, and phrases inside handle, link, or hashtag."""
    p1, p2 = "Official Fucking Show", "Fucking Show Tonight"
    q1, q2 = "Fuck The Crowd", "The Crowd Bitch"
    for keep_p in ((p1, p2), (p2, p1)):
        line = "Watch Official Fucking Show Tonight, fucking wild, Official Fucking Show Tonight, shit!"
        got = mild_words.mask_text(line, mask_swears=True, keep_exact=keep_p)
        assert got.count("Official Fucking Show Tonight") == 2, f"partial overlap broken for {keep_p}: {got!r}"
        assert got.lower().count("fucking") == 2 and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    for keep_q in ((q1, q2), (q2, q1)):
        line = "Chant Fuck The Crowd Bitch while fucking haters talk shit!"
        got = mild_words.mask_text(line, mask_swears=True, keep_exact=keep_q)
        assert "Fuck The Crowd Bitch" in got, f"two-sided partial overlap broken for {keep_q}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    for keep_t in (("FuckOne", "ShitTwo"), ("ShitTwo", "FuckOne")):
        got = mild_words.mask_text("Drop FuckOneShitTwo right now, fucking bitch!", mask_swears=True, keep_exact=keep_t)
        assert "FuckOneShitTwo" in got, f"zero-gap touching phrases broken: {got!r}"
        assert "fucking" not in got.lower() and "bitch" not in got.lower()

    for keep_ts in (("Fuck One", "Shit Two"), ("Shit Two", "Fuck One")):
        got = mild_words.mask_text("Say Fuck One Shit Two then fucking bitch!", mask_swears=True, keep_exact=keep_ts)
        assert "Fuck One Shit Two" in got, f"space-touching phrases broken: {got!r}"
        assert "fucking" not in got.lower() and "bitch" not in got.lower()

    nested_keep = ("FuckThaPolice", "ThaPolice")
    for keep_h in (nested_keep, tuple(reversed(nested_keep))):
        got_handle = mild_words.mask_text(
            "Follow @FuckThaPoliceOfficial and @bitch_dj and fucking watch shit",
            mask_swears=True,
            keep_exact=keep_h,
        )
        assert "@FuckThaPoliceOfficial" in got_handle and "@bitch_dj" in got_handle, f"phrase inside handle broken: {got_handle!r}"
        assert "fucking" not in got_handle.lower() and "shit" not in got_handle.lower()

        got_link = mild_words.mask_text(
            "Open https://music.example.com/fuck/FuckThaPolice/live and fucking play shit",
            mask_swears=True,
            keep_exact=keep_h,
        )
        assert "https://music.example.com/fuck/FuckThaPolice/live" in got_link, f"phrase inside link broken: {got_link!r}"
        assert "fucking" not in got_link.lower() and "shit" not in got_link.lower()

        got_tag = mild_words.mask_text(
            "Post #FuckThaPolice and #fuckthapolice and fucking #shit",
            mask_swears=True,
            keep_exact=(*keep_h, "#FuckThaPolice"),
        )
        assert "#FuckThaPolice" in got_tag and "#fuckthapolice" in got_tag, f"whole hashtag broken: {got_tag!r}"
        assert "fucking" not in got_tag.lower() and "#shit" not in got_tag.lower()


def test_mw3_keep_exact_overlaps_through_mask_words():
    """keep_exact (3): nested, partial, touching, repeated, and handle/link/hashtag phrases split across caption words."""
    keep_orders = [
        (
            "I Don't Give A Fuck",
            "Give A Fuck",
            "Don't Give",
            "Official Fucking Show",
            "Fucking Show Tonight",
            "Fuck One",
            "Shit Two",
            "FuckThaPolice",
            "ThaPolice",
        ),
        (
            "Give A Fuck",
            "Don't Give",
            "I Don't Give A Fuck",
            "Fucking Show Tonight",
            "Official Fucking Show",
            "Shit Two",
            "Fuck One",
            "ThaPolice",
            "FuckThaPolice",
        ),
    ]
    raw_tokens = [
        "Play", "I", "Don't", "Give", "A", "Fuck",
        "bro", "fucking", "crazy",
        "I", "Don't", "Give", "A", "Fuck",
        "live", "shit",
        "Official", "Fucking", "Show", "Tonight",
        "with", "nigga",
        "Fuck", "One", "Shit", "Two",
        "@FuckThaPoliceOfficial", "#FuckThaPolice",
        "bitch",
    ]
    expected_tokens = [
        "Play", "I", "Don't", "Give", "A", "Fuck",
        "bro", "f**king", "crazy",
        "I", "Don't", "Give", "A", "Fuck",
        "live", "sh*t",
        "Official", "Fucking", "Show", "Tonight",
        "with", "n****",
        "Fuck", "One", "Shit", "Two",
        "@FuckThaPoliceOfficial", "#FuckThaPolice",
        "b***h",
    ]
    words = [
        {"word": tok, "start": round(i * 0.25, 2), "end": round(i * 0.25 + 0.20, 2)}
        for i, tok in enumerate(raw_tokens)
    ]

    for keep in keep_orders:
        got_words = mild_words.mask_words(words, mask_swears=True, keep_exact=keep)
        assert [w["word"] for w in got_words] == expected_tokens
        assert [(w["start"], w["end"]) for w in got_words] == [(w["start"], w["end"]) for w in words]


def test_mw3_keep_exact_whole_tag_stays_while_longer_containing_tag_is_masked():
    """keep_exact protects whole words, handles, and tags: exact #FuckThaPolice stays while longer #FuckThaPoliceLive is masked."""
    keep = ("FuckThaPolice", "ThaPolice", "fuck_tha_police")
    got = mild_words.mask_text(
        "Post #FuckThaPolice #fuck_tha_police #FuckThaPoliceLive #so_fuck_tha_police_live and fucking #shit",
        mask_swears=True,
        keep_exact=keep,
    )
    assert "#FuckThaPolice " in got
    assert "#fuck_tha_police " in got
    assert "#FuckThaPoliceLive" not in got and "#F**kThaPoliceLive" in got
    assert "#so_fuck_tha_police_live" not in got and "#so_f**k_tha_police_live" in got
    assert "fucking" not in got.lower() and "#shit" not in got.lower()

    words = [
        {"word": "#FuckThaPolice", "start": 0.0, "end": 0.2},
        {"word": "#FuckThaPoliceLive", "start": 0.2, "end": 0.4},
        {"word": "#so_fuck_tha_police_live", "start": 0.4, "end": 0.6},
        {"word": "fucking", "start": 0.6, "end": 0.8},
    ]
    out_w = mild_words.mask_words(words, mask_swears=True, keep_exact=keep)
    assert [w["word"] for w in out_w] == [
        "#FuckThaPolice",
        "#F**kThaPoliceLive",
        "#so_f**k_tha_police_live",
        "f**king",
    ]


# ---------------------------------------------------------------------------
# MW4: Split words across tokens and hyphen line breaks
# ---------------------------------------------------------------------------

def test_mw4_split_words_across_tokens_and_line_breaks():
    pair = [
        {"word": "fu", "start": 0.50, "end": 0.70},
        {"word": "ck", "start": 0.80, "end": 1.05},
    ]
    out = mild_words.mask_words(pair, mask_swears=True)
    assert [w["word"] for w in out] == ["f*", "*k"]
    assert [(w["start"], w["end"]) for w in out] == [(0.50, 0.70), (0.80, 1.05)]

    far = [
        {"word": "fu", "start": 0.0, "end": 0.2},
        {"word": "ck", "start": 0.7, "end": 0.9},
    ]
    assert [w["word"] for w in mild_words.mask_words(far, mask_swears=True)] == ["fu", "ck"]

    assert mild_words.mask_text(r"fu-\Nck", mask_swears=True) == r"f*-\N*k"
    assert mild_words.mask_text("fu-\nck", mask_swears=True) == "f*-\n*k"


# ---------------------------------------------------------------------------
# MW5: Strict C_clean replacement in pick_clean_variant
# ---------------------------------------------------------------------------

def test_mw5_pick_clean_variant_strict_c_clean_cases():
    """MW5: C_clean = {c : f(c, mu, K) == c}; even one masked word disqualifies a candidate."""
    best_mostly = {"text": "Fucking shit bitch", "score": 100}
    lightly_masked_high = {
        "text": "Kai yelled fucking loudly right after winning the buzzer in overtime",
        "score": 95,
    }
    fully_clean_low = {"text": "Kai celebrates right after winning the buzzer", "score": 50}
    fully_clean_mid = {"text": "Crowd erupts right after Kai wins the buzzer", "score": 70}

    assert mild_words.mostly_masked(best_mostly["text"], mask_swears=True) is True
    assert mild_words.mostly_masked(lightly_masked_high["text"], mask_swears=True) is False
    assert mild_words.mask_text(lightly_masked_high["text"], mask_swears=True) != lightly_masked_high["text"]

    # 1. Higher-ranked 1-masked-word candidate skipped in favor of lower-ranked fully clean candidate.
    picked = mild_words.pick_clean_variant(
        [best_mostly, lightly_masked_high, fully_clean_low, fully_clean_mid],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert picked is fully_clean_mid

    # 2. No candidate is clean -> best stays.
    slur_one = {"text": "That nigga stunned the whole crowd right at the final buzzer", "score": 90}
    assert mild_words.pick_clean_variant(
        [best_mostly, lightly_masked_high, slur_one],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=True,
    ) is best_mostly

    # 3. Best is only lightly masked -> best stays.
    assert mild_words.pick_clean_variant(
        [lightly_masked_high, fully_clean_mid, fully_clean_low],
        text_of=lambda c: c["text"],
        best=lightly_masked_high,
        rank=lambda c: c["score"],
        mask_swears=True,
    ) is lightly_masked_high

    # 4a. mask_swears=False: only slurs count; 1-slur candidate is NOT clean, swear-only candidate IS clean.
    slur_best = {"text": "Nigga faggot retard", "score": 100}
    one_slur_high = {"text": "That nigga stunned the whole crowd right after winning the buzzer", "score": 95}
    one_swear_mid = {"text": "Kai yelled fucking loudly right after winning the final buzzer", "score": 85}
    plain_low = {"text": "Kai celebrates right after winning the final buzzer", "score": 60}

    assert mild_words.pick_clean_variant(
        [slur_best, one_slur_high, one_swear_mid, plain_low],
        text_of=lambda c: c["text"],
        best=slur_best,
        rank=lambda c: c["score"],
        mask_swears=False,
    ) is one_swear_mid

    # 4b. mask_swears=False: best with only strong swears is NOT mostly masked -> best stays.
    assert mild_words.pick_clean_variant(
        [best_mostly, plain_low],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=False,
    ) is best_mostly


# ---------------------------------------------------------------------------
# MW6: Exact text handed to each platform's poster (Instagram, YouTube, TikTok)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_mw6_generated_title_caption_and_hashtags_handed_to_each_platform_poster(world, platform):
    required_tags = ["#Ad", "#FuckTheNoise", "#GameNight"]
    required_mentions = ["@fuckingshow", "@esports"]
    rules_text = 'Mandatory text: "Official Shit Show Live"'
    sf = {"mandatory_caption_lines": ["Official Shit Show Live"]}
    camp = make_campaign(
        id=f"mw6-gen-{platform}",
        platforms=[platform],
        required_tags=required_tags,
        required_mentions=required_mentions,
        brief_text=rules_text,
        score_factors=sf,
    )
    cid = world.add_paid(
        f"gen-{platform}",
        platform,
        campaign=camp.id,
        required_tags=required_tags,
        required_mentions=required_mentions,
        brief_text=rules_text,
        score_factors=sf,
    )

    hook = "No fucking way these niggas hit that shit"
    topical_tags = ["#gaming", "#bullshit", "#fuck", "#highlights"]

    built = clip_mod.build_caption(camp, hook, topical_tags, platform, "gaming", rules_text=rules_text)
    assert "fucking" not in built["title"].lower()
    assert "niggas" not in built["title"].lower()
    assert "f**king" in built["title"].lower()
    assert "n****s" in built["title"].lower()
    assert "#bullshit" not in [t.casefold() for t in built["hashtags"]]
    assert "#fuck" not in [t.casefold() for t in built["hashtags"]]
    assert "#fuckthenoise" in [t.casefold() for t in built["hashtags"]]

    res = _send(world, cid, platform, built["caption"], built["hashtags"], built["title"])
    assert res.status == "published", res
    tries = world.tries(cid)
    assert len(tries) == 1
    handed = tries[0]
    handed_text = handed["text"]

    # 1. Required hashtags, mentions, and exact campaign line stay completely unchanged!
    assert "#fuckthenoise" in handed_text.casefold()
    assert "#gamenight" in handed_text.casefold()
    assert "@fuckingshow" in handed_text.casefold()
    assert "@esports" in handed_text.casefold()
    assert "Official Shit Show Live" in handed_text

    # 2. Non-required topical hashtags containing a masked word are dropped.
    handed_tags = _hashtags(handed_text)
    assert "#fuck" not in handed_tags
    assert "#bullshit" not in handed_tags

    # 3. Generated prose outside required spans has NO unmasked slurs or strong swears.
    scrubbed = handed_text
    for keep in ("#FuckTheNoise", "@fuckingshow", "Official Shit Show Live"):
        scrubbed = re.sub(re.escape(keep), "", scrubbed, flags=re.IGNORECASE)
    assert "fucking" not in scrubbed.lower(), handed_text
    assert "niggas" not in scrubbed.lower(), handed_text
    assert "shit" not in scrubbed.lower(), handed_text
    assert "f**king" in scrubbed.lower(), handed_text
    assert "n****s" in scrubbed.lower(), handed_text

    # 4. YouTube title handed to youtube.upload_short is also masked!
    if platform == "youtube":
        handed_title = handed["title"]
        assert handed_title is not None
        scrub_t = handed_title
        for keep in ("#FuckTheNoise", "@fuckingshow", "Official Shit Show Live"):
            scrub_t = re.sub(re.escape(keep), "", scrub_t, flags=re.IGNORECASE)
        assert "fucking" not in scrub_t.lower(), handed_title
        assert "niggas" not in scrub_t.lower(), handed_title
        assert "shit" not in scrub_t.lower(), handed_title
        assert "f**king" in handed_title.lower(), handed_title


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_mw6_pre_post_guard_masks_stale_unmasked_caption_at_poster(world, platform):
    """Even if an older/stale DB clip hands unmasked prose directly to post(), MW6 masks it before typing."""
    required_tags = ["#Ad", "#OfficialDrop"]
    required_mentions = ["@fuckingshow"]
    camp = make_campaign(
        id=f"mw6-stale-{platform}",
        platforms=[platform],
        required_tags=required_tags,
        required_mentions=required_mentions,
        brief_text="Use relevant hashtags.",
    )
    cid = world.add_paid(
        f"stale-{platform}",
        platform,
        campaign=camp.id,
        required_tags=required_tags,
        required_mentions=required_mentions,
        brief_text="Use relevant hashtags.",
    )

    raw_caption = "#Ad That fucking nigga hit the wildest shit @fuckingshow #OfficialDrop #clutch"
    raw_title = "That fucking nigga hit the wildest shit"
    res = _send(world, cid, platform, raw_caption, ["#Ad", "#OfficialDrop", "#clutch"], raw_title)
    assert res.status == "published", res
    handed = world.tries(cid)[0]
    handed_text = handed["text"]

    assert "@fuckingshow" in handed_text.casefold()
    assert "#officialdrop" in _hashtags(handed_text)

    scrubbed = re.sub(r"@fuckingshow", "", handed_text, flags=re.IGNORECASE)
    assert "fucking" not in scrubbed.lower(), handed_text
    assert "nigga" not in scrubbed.lower(), handed_text
    assert "shit" not in scrubbed.lower(), handed_text
    assert "f**king" in scrubbed.lower(), handed_text

    if platform == "youtube":
        scrub_t = re.sub(r"@fuckingshow", "", handed["title"], flags=re.IGNORECASE)
        assert "fucking" not in scrub_t.lower(), handed["title"]
        assert "nigga" not in scrub_t.lower(), handed["title"]
        assert "shit" not in scrub_t.lower(), handed["title"]
        assert "f**king" in scrub_t.lower(), handed["title"]


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_mw6_pre_post_guard_drops_inline_profane_hashtag_without_corrupting_title(world, platform):
    """MW6: non-required topical hashtags containing a masked word must be dropped, not masked to #bullsh*t."""
    camp = make_campaign(
        id=f"mw6-tagdrop-{platform}",
        platforms=[platform],
        required_tags=["#Ad", "#OfficialDrop"],
        required_mentions=["@brand"],
        brief_text="Use relevant hashtags.",
    )
    cid = world.add_paid(
        f"tagdrop-{platform}",
        platform,
        campaign=camp.id,
        required_tags=camp.required_tags,
        required_mentions=camp.required_mentions,
        brief_text=camp.brief_text,
    )
    raw_caption = "#Ad Wild play @brand #OfficialDrop #bullshit #clutch"
    res = _send(world, cid, platform, raw_caption, ["#Ad", "#OfficialDrop", "#bullshit", "#clutch"], "Wild play")
    assert res.status == "published", res
    handed = world.tries(cid)[0]
    assert "#bullshit" not in handed["text"].lower(), handed["text"]
    assert "#bullsh*t" not in handed["text"].lower(), handed["text"]
    if platform == "youtube":
        assert "*t" not in handed["title"], handed["title"]


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_mw6_owner_exact_caption_reaches_each_platform_poster_unchanged(world, platform):
    camp = make_campaign(
        id=f"mw6-exact-{platform}",
        platforms=[platform],
        required_tags=["#Ad", "#CreatorDrop"],
        required_mentions=["@brand"],
        brief_text="Exact owner caption test.",
    )
    cid = world.add_paid(
        f"exact-{platform}",
        platform,
        campaign=camp.id,
        required_tags=camp.required_tags,
        required_mentions=camp.required_mentions,
        brief_text=camp.brief_text,
    )
    owner_caption = "#Ad Owner typed fucking raw shit line for @brand #CreatorDrop"
    owner_title = "Owner typed fucking raw title"
    ec().set(world.conn, cid, owner_caption, owner_title)

    # Run through the real recheck + post stages so EC5 snapshots and approves the exact caption.
    tries = post_until_tried(world, cid)
    assert len(tries) == 1
    handed = tries[0]
    assert handed["platform"] == platform
    assert handed["text"] == owner_caption
    if platform == "youtube":
        assert handed["title"] == owner_title


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_mw6_owner_unpaid_caption_reaches_each_platform_poster_unchanged(world, platform):
    acct = {"instagram": "ig1", "youtube": "yt1", "tiktok": "tt1"}[platform]
    owner_first = "Owner unpaid clip: Dick Cheney and fucking raw shit stay verbatim"
    owner_caption = world.caption(owner_first)
    owner_title = "Owner unpaid fucking title"
    made = world.add_unpaid(
        f"unpaid-{platform}",
        acct,
        caption=owner_caption,
        tags=["#vlog"],
        title=owner_title,
    )
    cid = made.id
    res = _send(world, cid, platform, owner_caption, ["#vlog"], owner_title)
    assert res.status == "published", res
    handed = world.tries(cid)[0]
    assert owner_first in handed["text"]
    assert "fucking" in handed["text"]
    assert "shit" in handed["text"]
    if platform == "youtube":
        assert handed["title"] == owner_first
        assert "fucking" in handed["title"] and "shit" in handed["title"]


def test_mw6_build_caption_drops_camelcase_profane_topical_hashtag():
    """MW6: has_masked_word('#FuckingWild') is True, so build_caption must drop #FuckingWild."""
    assert mild_words.has_masked_word("#FuckingWild") is True
    camp = make_campaign(
        id="mw6-camel-tag",
        platforms=["instagram"],
        required_tags=["#Ad", "#GameNight"],
        required_mentions=["@esports"],
        brief_text="Use relevant hashtags.",
    )
    built = clip_mod.build_caption(camp, "Wild overtime finish", ["#gaming", "#FuckingWild"], "instagram", "gaming")
    assert "#fuckingwild" not in [t.casefold() for t in built["hashtags"]], built["hashtags"]


def test_mw6_disclosure_generated_text_masks_and_keeps_required():
    camp = make_campaign(
        id="mw6-disc",
        platforms=["instagram"],
        required_tags=["#Ad", "#FuckTheNoise"],
        required_mentions=["@fuckingshow"],
        brief_text='Mandatory text: "Official Shit Show Live"',
        score_factors={"mandatory_caption_lines": ["Official Shit Show Live"]},
    )
    out = disclosure.generated_text(
        "No fucking way this nigga did that Official Shit Show Live #FuckTheNoise @fuckingshow",
        camp,
        "instagram",
    )
    assert "#fuckthenoise" in out.casefold()
    assert "@fuckingshow" in out.casefold()
    assert "Official Shit Show Live" in out
    scrubbed = out
    for k in ("#FuckTheNoise", "@fuckingshow", "Official Shit Show Live"):
        scrubbed = re.sub(re.escape(k), "", scrubbed, flags=re.IGNORECASE)
    assert "fucking" not in scrubbed.lower()
    assert "nigga" not in scrubbed.lower()
    assert "f**king" in scrubbed.lower()


# ---------------------------------------------------------------------------
# MW7: Bot and engine word lists and outputs agree
# ---------------------------------------------------------------------------

def test_mw7_bot_and_engine_word_lists_and_outputs_agree():
    eng_mw = _load_engine_mild_words()
    assert mild_words.WORD_LISTS == eng_mw.WORD_LISTS
    assert mild_words.SLURS == eng_mw.SLURS
    assert mild_words.STRONG_SWEARS == eng_mw.STRONG_SWEARS

    samples = [
        "No fucking way these niggas pulled that shit off",
        "fuuuck sh1t b1tch f@ggot a$$hole",
        "Dick Cheney read Moby Dick in Scunthorpe class",
        "Dick Van Dyke graduated magna cum laude",
        r"{\an8}https://fuck.test/@shit #KeepFuck",
        r"fu-\Nck and sh-\nit",
    ]
    for s in samples:
        for mu in (True, False):
            assert mild_words.mask_text(s, mask_swears=mu, keep_exact=("#KeepFuck",)) == eng_mw.mask_text(
                s, mask_swears=mu, keep_exact=("#KeepFuck",)
            )
            assert mild_words.has_masked_word(s, mask_swears=mu) == eng_mw.has_masked_word(s, mask_swears=mu)
            assert mild_words.mostly_masked(s, mask_swears=mu) == eng_mw.mostly_masked(s, mask_swears=mu)
