"""Specification-derived tests for footage origin recording in fetch.run.

Rules tested:
- fetch.run records a YouTube video's full link with its video id in both source_meta
  and the source_origin table for watch, youtu.be, and shorts links.
- A link with a private token in its query (for example a signed file link) is recorded
  without the query string in both source_meta and source_origin.
- Two different videos never share an origin.
Fixed Hypothesis seed: 20261228.
"""
from __future__ import annotations

from pathlib import Path

from hypothesis import HealthCheck, assume, given, seed, settings
from hypothesis import strategies as st

from autoclip import config, db, fetch, research
from autoclip.types import Campaign

SEED = 20261228
YT_ID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"


def _setup_home(root: Path) -> config.Config:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(
        "accounts:\n"
        "  - id: tt1\n"
        "    platform: tiktok\n"
        '    handle: "tt_fetch"\n'
        '    niche: "gaming"\n'
        "    active: true\n"
        "    posting: true\n",
        encoding="utf-8",
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.close()
    return cfg


def _make_campaign(cid: str, urls: list[str]) -> Campaign:
    return Campaign(
        id=cid,
        source="contentrewards",
        url=f"https://example.invalid/c/{cid}",
        title=f"Campaign {cid}",
        kind="clipping",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 2.0},
        source_footage_urls=urls,
    )


def _fake_downloader():
    seq = [0]

    def _dl(url: str, dest_dir: Path) -> list[Path]:
        seq[0] += 1
        out = Path(dest_dir) / f"src_{seq[0]}.mp4"
        out.write_bytes(b"fake-footage-" + url.encode("utf-8") + f"-{seq[0]}".encode("utf-8"))
        return [out]

    return _dl


def _origin_row(conn, sha256: str) -> str | None:
    row = conn.execute("SELECT video_url FROM source_origin WHERE sha256 = ?", (sha256,)).fetchone()
    return str(row["video_url"]) if row and row["video_url"] else None


def test_fetch_origin_youtube_watch_youtu_be_and_shorts_keep_video_id_in_meta_and_origin(tmp_path):
    """fetch.run records full YouTube links with their video id in both source_meta and
    source_origin for watch, youtu.be, and shorts links, stripping extra query parameters."""
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    cases = [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s&si=share123", "dQw4w9WgXcQ"),
        ("https://youtu.be/abcDEF12345?si=privateshare&t=15", "abcDEF12345"),
        ("https://www.youtube.com/shorts/xyz98765432?feature=share", "xyz98765432"),
        ("https://m.youtube.com/watch?v=MobVid12345&list=PL999&token=LEAK", "MobVid12345"),
    ]
    camp = _make_campaign("c_yt_forms", [u for u, _ in cases])
    db.save_campaign(conn, camp)

    sources = fetch.run(conn, cfg, "c_yt_forms", downloader=_fake_downloader())
    assert len(sources) == len(cases)

    recorded_origins: list[str] = []
    for src, (_, vid_id) in zip(sources, cases):
        expected = f"https://www.youtube.com/watch?v={vid_id}"
        meta = fetch.source_meta(conn, src.sha256)
        assert meta is not None
        assert meta.get("origin_url") == expected
        assert vid_id in meta["origin_url"]
        assert "share123" not in meta["origin_url"]
        assert "privateshare" not in meta["origin_url"]
        assert "LEAK" not in meta["origin_url"]

        origin_tbl = _origin_row(conn, src.sha256)
        assert origin_tbl == expected
        assert research.origin_url(conn, src.sha256) == expected
        recorded_origins.append(origin_tbl)

    # Every distinct video gets its own distinct origin
    assert len(set(recorded_origins)) == len(cases)
    conn.close()


def test_fetch_origin_private_token_query_stripped_for_signed_file_links(tmp_path):
    """fetch.run records signed/tokenized file links without the query string in both
    source_meta and source_origin, never persisting private tokens."""
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    cases = [
        (
            "https://cdn.example.invalid/media/clip_one.mp4?token=TOPSECRET999&expires=1999999999",
            "https://cdn.example.invalid/media/clip_one.mp4",
            "TOPSECRET999",
        ),
        (
            "https://storage.googleapis.com/bucket/folder/vid2.mp4?X-Goog-Signature=deadbeef42&X-Goog-Credential=mycred",
            "https://storage.googleapis.com/bucket/folder/vid2.mp4",
            "deadbeef42",
        ),
        (
            "https://files.example.invalid/dl/clip3.mp4?sig=PRIVATESIG&auth=SECRETKEY",
            "https://files.example.invalid/dl/clip3.mp4",
            "PRIVATESIG",
        ),
    ]
    camp = _make_campaign("c_signed", [u for u, _, _ in cases])
    db.save_campaign(conn, camp)

    sources = fetch.run(conn, cfg, "c_signed", downloader=_fake_downloader())
    assert len(sources) == len(cases)

    for src, (_, expected_clean, secret) in zip(sources, cases):
        meta = fetch.source_meta(conn, src.sha256)
        assert meta is not None
        assert meta.get("origin_url") == expected_clean
        assert "?" not in meta["origin_url"]
        assert secret not in meta["origin_url"]

        origin_tbl = _origin_row(conn, src.sha256)
        assert origin_tbl == expected_clean
        assert "?" not in origin_tbl
        assert secret not in origin_tbl
        assert research.origin_url(conn, src.sha256) == expected_clean
    conn.close()


def test_fetch_origin_two_different_videos_never_share_origin(tmp_path):
    """Two different YouTube videos (watch or shorts) fetched in the same campaign never
    collapse to the same origin URL."""
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    urls = [
        "https://www.youtube.com/watch?v=VideoAlpha1",
        "https://www.youtube.com/watch?v=VideoBravo2",
        "https://www.youtube.com/shorts/ShortAlpha1",
        "https://www.youtube.com/shorts/ShortBravo2",
    ]
    camp = _make_campaign("c_distinct", urls)
    db.save_campaign(conn, camp)

    sources = fetch.run(conn, cfg, "c_distinct", downloader=_fake_downloader())
    assert len(sources) == 4
    meta_origins = [fetch.source_meta(conn, s.sha256)["origin_url"] for s in sources]
    table_origins = [_origin_row(conn, s.sha256) for s in sources]
    assert len(set(meta_origins)) == 4
    assert len(set(table_origins)) == 4
    assert meta_origins == table_origins
    conn.close()


@seed(SEED)
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    vid_a=st.text(alphabet=YT_ID_ALPHABET, min_size=11, max_size=11),
    vid_b=st.text(alphabet=YT_ID_ALPHABET, min_size=11, max_size=11),
    form_a=st.sampled_from(["watch", "youtu_be", "shorts"]),
    form_b=st.sampled_from(["watch", "youtu_be", "shorts"]),
    secret_tok=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=16),
    file_slug=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=12),
)
def test_fetch_origin_property_seeded_youtube_ids_preserved_and_private_queries_stripped(
    tmp_path_factory, vid_a, vid_b, form_a, form_b, secret_tok, file_slug
):
    """Property: Any two distinct YouTube video IDs across watch/youtu.be/shorts forms record
    distinct full origins containing their video IDs in both source_meta and source_origin,
    while any signed file URL with a private token query is recorded without the query."""
    assume(vid_a != vid_b)

    tok = f"PRIVTOK_{secret_tok}"

    def _fmt_yt(form: str, vid: str) -> str:
        if form == "watch":
            return f"https://www.youtube.com/watch?v={vid}&si={tok}&t=9s"
        if form == "youtu_be":
            return f"https://youtu.be/{vid}?si={tok}"
        return f"https://www.youtube.com/shorts/{vid}?feature=share&token={tok}"

    url_a = _fmt_yt(form_a, vid_a)
    url_b = _fmt_yt(form_b, vid_b)
    url_signed = f"https://files.example.invalid/signed/{file_slug}.mp4?token={tok}&sig=xyz"

    root = tmp_path_factory.mktemp("fetch_orig_prop")
    cfg = _setup_home(root)
    conn = db.connect(cfg)
    camp = _make_campaign("c_prop_orig", [url_a, url_b, url_signed])
    db.save_campaign(conn, camp)

    sources = fetch.run(conn, cfg, "c_prop_orig", downloader=_fake_downloader())
    assert len(sources) == 3

    orig_a_meta = fetch.source_meta(conn, sources[0].sha256)["origin_url"]
    orig_b_meta = fetch.source_meta(conn, sources[1].sha256)["origin_url"]
    orig_s_meta = fetch.source_meta(conn, sources[2].sha256)["origin_url"]

    orig_a_tbl = _origin_row(conn, sources[0].sha256)
    orig_b_tbl = _origin_row(conn, sources[1].sha256)
    orig_s_tbl = _origin_row(conn, sources[2].sha256)
    conn.close()

    assert orig_a_meta == orig_a_tbl == f"https://www.youtube.com/watch?v={vid_a}"
    assert orig_b_meta == orig_b_tbl == f"https://www.youtube.com/watch?v={vid_b}"
    assert orig_a_tbl != orig_b_tbl
    assert tok not in orig_a_tbl and tok not in orig_b_tbl

    assert orig_s_meta == orig_s_tbl == f"https://files.example.invalid/signed/{file_slug}.mp4"
    assert "?" not in orig_s_tbl
    assert tok not in orig_s_tbl
