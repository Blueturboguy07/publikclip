"""known_phashes handed to the engine holds hashes of posted clips only (ROUND-SPEC.md, K1 to K3).

Written from ROUND-SPEC.md and the public contract (clip.build_options and the clips and posts tables).

Rules under test:
  K1: known_phashes(job) = { phash(c) : c is a clip of a source other than the job's source, phash(c) is
      a non-empty string, and c has at least one post row with a clip-blocking status
      (published, unknown, pending, lost) }, as a sorted list without duplicates.
  K2: a clip with only failed posts, or no post, contributes nothing; a clip posted on any account or
      platform contributes once.
  K3: clips of the job's own source never contribute.
  K4: everything else in build_options is unchanged.
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from autoclip import clip
from autoclip.types import Source
from test_properties_phash import SRC_S, SRC_T, SRC_U, _make_scan_world

BLOCKING = ["published", "unknown", "pending", "lost"]
NON_BLOCKING = ["failed", "failed_safe"]
ALL_POST_STATUSES = BLOCKING + NON_BLOCKING
ACCOUNTS = [("ig1", "instagram"), ("ig2", "instagram"), ("yt1", "youtube")]

H1 = "1111111111111111"
H2 = "2222222222222222"
H3 = "3333333333333333"
H4 = "4444444444444444"
H5 = "5555555555555555"

_HASH_POOL = [H1, H2, H3, H4, H5, ""]


def _opts(w, job_src):
    if job_src is None:
        return clip.build_options(w.conn, w.cfg, w.campaign, None)
    src = Source(campaign_id=w.campaign.id, path=str(w.root / "job.mp4"), sha256=job_src)
    return clip.build_options(w.conn, w.cfg, w.campaign, src)


def _seed(w, name, *, src, phash, clip_status, post_statuses):
    """Insert a clip and one post row per entry of post_statuses, then force the clip row status."""
    cid = w.add_clip(name, source_sha256=src, phash=phash, status=clip_status)
    for idx, pst in enumerate(post_statuses):
        acct, plat = ACCOUNTS[idx % len(ACCOUNTS)]
        w.add_post(cid, account_id=acct, platform=plat, status=pst)
    # The clip status must not matter: only post rows decide. Restore the generated one.
    w.conn.execute("UPDATE clips SET status=? WHERE id=?", (clip_status, cid))
    w.conn.commit()
    return cid


# ==========================================================================================================
# Example tests
# ==========================================================================================================
def test_unposted_ready_clip_contributes_nothing():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="ready", post_statuses=[])
        assert _opts(w, SRC_S)["known_phashes"] == []


def test_excluded_clip_without_posts_contributes_nothing():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="excluded", post_statuses=[])
        assert _opts(w, SRC_S)["known_phashes"] == []


def test_clip_marked_posted_but_with_no_post_row_contributes_nothing():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=[])
        assert _opts(w, SRC_S)["known_phashes"] == []


@pytest.mark.parametrize("pst", BLOCKING)
def test_each_blocking_post_status_contributes(pst):
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="ready", post_statuses=[pst])
        assert _opts(w, SRC_S)["known_phashes"] == [H1]


@pytest.mark.parametrize("pst", NON_BLOCKING)
def test_failed_post_only_contributes_nothing(pst):
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=[pst])
        assert _opts(w, SRC_S)["known_phashes"] == []


def test_all_failed_posts_on_several_accounts_contribute_nothing():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=["failed", "failed_safe", "failed"])
        assert _opts(w, SRC_S)["known_phashes"] == []


def test_failed_plus_published_post_contributes():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=["failed", "published"])
        assert _opts(w, SRC_S)["known_phashes"] == [H1]


def test_clip_posted_on_three_accounts_and_two_platforms_contributes_once():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=["published", "published", "published"])
        assert _opts(w, SRC_S)["known_phashes"] == [H1]


def test_two_posted_clips_sharing_a_hash_contribute_one_entry():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=["published"])
        _seed(w, "b", src=SRC_U, phash=H1, clip_status="posted", post_statuses=["unknown"])
        assert _opts(w, SRC_S)["known_phashes"] == [H1]


def test_own_source_posted_clip_never_contributes():
    with _make_scan_world() as w:
        _seed(w, "own", src=SRC_S, phash=H1, clip_status="posted", post_statuses=["published"])
        _seed(w, "other", src=SRC_T, phash=H2, clip_status="posted", post_statuses=["published"])
        assert _opts(w, SRC_S)["known_phashes"] == [H2]


def test_empty_hash_of_posted_clip_is_left_out():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_T, phash="", clip_status="posted", post_statuses=["published"])
        _seed(w, "b", src=SRC_T, phash=H3, clip_status="posted", post_statuses=["published"])
        assert _opts(w, SRC_S)["known_phashes"] == [H3]


def test_output_is_sorted_and_deterministic():
    with _make_scan_world() as w:
        for name, ph in [("a", H5), ("b", H2), ("c", H4), ("d", H1), ("e", H3)]:
            _seed(w, name, src=SRC_T, phash=ph, clip_status="posted", post_statuses=["published"])
        first = _opts(w, SRC_S)["known_phashes"]
        second = _opts(w, SRC_S)["known_phashes"]
        assert first == [H1, H2, H3, H4, H5]
        assert second == first


def test_job_without_source_gets_every_posted_clip_hash_and_no_unposted_one():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_S, phash=H1, clip_status="posted", post_statuses=["published"])
        _seed(w, "b", src=SRC_T, phash=H2, clip_status="posted", post_statuses=["lost"])
        _seed(w, "c", src=SRC_U, phash=H3, clip_status="ready", post_statuses=[])
        assert _opts(w, None)["known_phashes"] == [H1, H2]


def test_job_with_empty_source_id_gets_every_posted_clip_hash():
    with _make_scan_world() as w:
        _seed(w, "a", src=SRC_S, phash=H1, clip_status="posted", post_statuses=["pending"])
        _seed(w, "b", src=SRC_T, phash=H2, clip_status="excluded", post_statuses=[])
        assert _opts(w, "")["known_phashes"] == [H1]


def test_28_of_53_scenario_only_posted_hashes_are_sent():
    """The live fault: 53 clips of other sources, 28 posted. Exactly the 28 hashes go to the engine."""
    with _make_scan_world() as w:
        posted = []
        for i in range(53):
            ph = f"{i + 1:016x}"
            if i < 28:
                _seed(w, f"p{i}", src=SRC_T, phash=ph, clip_status="posted", post_statuses=["published"])
                posted.append(ph)
            else:
                _seed(w, f"u{i}", src=SRC_U, phash=ph, clip_status="ready" if i % 2 else "excluded", post_statuses=[])
        known = _opts(w, SRC_S)["known_phashes"]
        assert len(known) == 28
        assert known == sorted(posted)


def test_other_options_unchanged_by_the_posting_state_of_clips():
    """K4: only known_phashes may differ between a world with posted clips and one without."""
    with _make_scan_world() as w1:
        _seed(w1, "a", src=SRC_T, phash=H1, clip_status="ready", post_statuses=[])
        base = _opts(w1, SRC_S)
    with _make_scan_world() as w2:
        _seed(w2, "a", src=SRC_T, phash=H1, clip_status="posted", post_statuses=["published"])
        posted = _opts(w2, SRC_S)
    assert base["known_phashes"] == [] and posted["known_phashes"] == [H1]
    assert {k: v for k, v in base.items() if k != "known_phashes"} == {
        k: v for k, v in posted.items() if k != "known_phashes"
    }


# ==========================================================================================================
# Properties K1, K2, K3 (derandomized)
# ==========================================================================================================
_post_list = st.lists(st.sampled_from(ALL_POST_STATUSES), min_size=0, max_size=4)
_row = st.tuples(
    st.sampled_from(["", SRC_S, SRC_T, SRC_U]),  # clip source
    st.sampled_from(_HASH_POOL),
    st.sampled_from(["ready", "posted", "excluded", "failed"]),
    _post_list,
)
_job_src = st.sampled_from([None, "", SRC_S, SRC_T, SRC_U, "d" * 64])


def _expected(rows, job_src):
    return sorted(
        {
            ph
            for (src, ph, _cst, posts) in rows
            if ph and any(p in BLOCKING for p in posts) and not (job_src and src == job_src)
        }
    )


@settings(max_examples=150, deadline=None, derandomize=True)
@given(rows=st.lists(_row, min_size=0, max_size=8), job_src=_job_src)
def test_K1_known_phashes_posted_clips_of_other_sources(rows, job_src):
    with _make_scan_world() as w:
        for idx, (src, ph, cst, posts) in enumerate(rows):
            _seed(w, f"k{idx}", src=src, phash=ph, clip_status=cst, post_statuses=posts)
        got = _opts(w, job_src)["known_phashes"]
        assert got == _expected(rows, job_src)
        assert got == sorted(set(got))


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    posted_hashes=st.lists(st.sampled_from([H1, H2, H3]), min_size=0, max_size=4),
    dead_rows=st.lists(
        st.tuples(
            st.sampled_from([SRC_T, SRC_U]),
            st.sampled_from([H4, H5, H1]),
            st.sampled_from(["ready", "posted", "excluded", "failed"]),
            st.lists(st.sampled_from(NON_BLOCKING), min_size=0, max_size=3),
        ),
        min_size=0,
        max_size=6,
    ),
    blocking_posts=st.lists(st.sampled_from(BLOCKING), min_size=1, max_size=4),
)
def test_K2_clips_without_blocking_posts_add_nothing_and_multi_posts_count_once(
    posted_hashes, dead_rows, blocking_posts
):
    with _make_scan_world() as w1:
        for idx, ph in enumerate(posted_hashes):
            _seed(w1, f"p{idx}", src=SRC_T, phash=ph, clip_status="posted", post_statuses=[blocking_posts[0]])
        without = _opts(w1, SRC_S)["known_phashes"]
    with _make_scan_world() as w2:
        for idx, ph in enumerate(posted_hashes):
            # Same clip, but posted on several accounts and platforms: still one contribution.
            _seed(w2, f"p{idx}", src=SRC_T, phash=ph, clip_status="posted", post_statuses=blocking_posts)
        for idx, (src, ph, cst, posts) in enumerate(dead_rows):
            # Only failed posts, or no post, whatever the hash and the clip status.
            _seed(w2, f"d{idx}", src=src, phash=ph, clip_status=cst, post_statuses=posts)
        with_dead = _opts(w2, SRC_S)["known_phashes"]
    assert with_dead == without == sorted(set(posted_hashes))


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    own_rows=st.lists(
        st.tuples(
            st.sampled_from([H1, H2, H3, H4]),
            st.sampled_from(["ready", "posted", "excluded", "failed"]),
            _post_list,
        ),
        min_size=0,
        max_size=6,
    ),
    other_rows=st.lists(
        st.tuples(st.sampled_from([SRC_T, SRC_U]), st.sampled_from([H1, H2, H5]), _post_list),
        min_size=0,
        max_size=5,
    ),
)
def test_K3_own_source_clips_never_contribute(own_rows, other_rows):
    with _make_scan_world() as w1:
        for idx, (src, ph, posts) in enumerate(other_rows):
            _seed(w1, f"o{idx}", src=src, phash=ph, clip_status="posted", post_statuses=posts)
        baseline = _opts(w1, SRC_S)["known_phashes"]
    with _make_scan_world() as w2:
        for idx, (src, ph, posts) in enumerate(other_rows):
            _seed(w2, f"o{idx}", src=src, phash=ph, clip_status="posted", post_statuses=posts)
        for idx, (ph, cst, posts) in enumerate(own_rows):
            _seed(w2, f"s{idx}", src=SRC_S, phash=ph, clip_status=cst, post_statuses=posts)
        with_own = _opts(w2, SRC_S)["known_phashes"]
    assert with_own == baseline
