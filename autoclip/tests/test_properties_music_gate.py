"""Property tests for the music gate (ROUND-SPEC.md): MV5 (count), MV1/MV2 (kept set), MV4 (verdict iff).

Written against ROUND-SPEC.md and the call shapes of tests/test_music_gate.py without reading autoclip/src.
All properties use generated inputs with derandomize=True. Each one counts the cases it reached on both sides of its
condition and fails if either side was never reached. The campaigns of one test share one environment (fresh
campaign and source per generated case), run through the real clip stage over the fake engine.

  MV5     for a generated list of entries (modes music or speech), lane and kind: kept + dropped = total, and dropped =
          number of music entries when not music_ok, 0 when music_ok.
  MV1/2   the kept entries are exactly the expected ones: all of them when music_ok, the speech ones otherwise.
  MV4     the clip step ends with the NoSpeech verdict ("no dialogue for this campaign") iff total > 0 and every entry
          was dropped.
"""
from __future__ import annotations

from hypothesis import HealthCheck, example, given, settings, strategies as st

from test_music_gate import (  # noqa: F401  (fixtures are re-exported on purpose)
    MARKER, _plenty_of_disk, add_lane_campaign, engine, env, expected_dropped, expected_kept, music_ok, run_step)

KINDS = ["clipping", "ugc", "app_promo", "logo", "music"]
LANES = ["general", "sports", "music", "gaming"]

SETTINGS = dict(max_examples=60, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large,
                                       HealthCheck.filter_too_much, HealthCheck.function_scoped_fixture])

codes_st = st.text(alphabet="SMmP", min_size=1, max_size=6)
lane_st = st.sampled_from(LANES)
kind_st = st.sampled_from(KINDS)

# edge cases that must always be among the cases
EDGES = [("M", "general", "clipping"), ("S", "general", "clipping"), ("SM", "music", "clipping"),
         ("MM", "music", "music"), ("MP", "gaming", "ugc"), ("SMmP", "sports", "logo"), ("m", "general", "music")]


def music_count(codes: str) -> int:
    return sum(1 for c in codes if c in "MmP")


class Reach:
    def __init__(self) -> None:
        self.n = 0
        self.seen: dict[str, int] = {}

    def hit(self, key: str) -> None:
        self.seen[key] = self.seen.get(key, 0) + 1

    def cid(self) -> str:
        self.n += 1
        return f"cr-p{self.n}"


def with_examples(fn):
    for codes, lane, kind in EDGES:
        fn = example(codes=codes, lane=lane, kind=kind)(fn)
    return fn


def test_mv5_kept_plus_dropped_equals_total_and_dropped_equals_the_music_entries_when_gated(env, engine):
    reach = Reach()

    @settings(**SETTINGS)
    @given(codes=codes_st, lane=lane_st, kind=kind_st)
    @with_examples
    def prop(codes, lane, kind):
        camp = add_lane_campaign(env, reach.cid(), lane, kind)
        out = run_step(env, engine, camp, codes)

        dropped = out.dropped_count()
        want = 0 if music_ok(lane, kind) else music_count(codes)
        assert dropped == want, (codes, lane, kind)
        assert out.kept_count + dropped == len(codes), (codes, lane, kind)
        assert dropped == expected_dropped(codes, lane, kind)

        music = music_count(codes) > 0
        reach.hit("gated_with_music" if (not music_ok(lane, kind) and music) else
                  "allowed_with_music" if (music_ok(lane, kind) and music) else "no_music")

    prop()
    assert reach.seen.get("gated_with_music"), f"never reached a gated campaign with music entries: {reach.seen}"
    assert reach.seen.get("allowed_with_music"), f"never reached an allowed campaign with music entries: {reach.seen}"
    assert reach.seen.get("no_music"), f"never reached a source without music entries: {reach.seen}"


def test_mv1_mv2_the_kept_entries_are_exactly_the_expected_ones(env, engine):
    reach = Reach()

    @settings(**SETTINGS)
    @given(codes=codes_st, lane=lane_st, kind=kind_st)
    @with_examples
    def prop(codes, lane, kind):
        camp = add_lane_campaign(env, reach.cid(), lane, kind)
        out = run_step(env, engine, camp, codes)

        assert out.kept_codes() == expected_kept(codes, lane, kind), (codes, lane, kind)
        if not music_ok(lane, kind):
            assert set(out.pool_codes()) <= set("S"), (codes, lane, kind, out.pool_codes())

        reach.hit("some_dropped" if len(expected_kept(codes, lane, kind)) < len(codes) else "none_dropped")
        reach.hit("some_kept" if expected_kept(codes, lane, kind) else "none_kept")

    prop()
    for key in ("some_dropped", "none_dropped", "some_kept", "none_kept"):
        assert reach.seen.get(key), f"never reached {key}: {reach.seen}"


def test_mv4_the_verdict_happens_iff_the_source_has_entries_and_every_entry_was_dropped(env, engine):
    import autoclip.clip as clip

    reach = Reach()

    @settings(**SETTINGS)
    @given(codes=codes_st, lane=lane_st, kind=kind_st)
    @with_examples
    def prop(codes, lane, kind):
        camp = add_lane_campaign(env, reach.cid(), lane, kind)
        out = run_step(env, engine, camp, codes)

        every_dropped = len(codes) > 0 and expected_kept(codes, lane, kind) == ""
        if every_dropped:
            assert isinstance(out.error, clip.NoSpeech), (codes, lane, kind)
            assert isinstance(out.error, clip.SourceVerdict)
            assert MARKER in str(out.error).lower()
            assert out.rows == []
        else:
            assert out.error is None, (codes, lane, kind, out.error)
            assert out.kept_count == len(expected_kept(codes, lane, kind))

        reach.hit("verdict" if every_dropped else "no_verdict")

    prop()
    assert reach.seen.get("verdict"), f"never reached a verdict case: {reach.seen}"
    assert reach.seen.get("no_verdict"), f"never reached a no-verdict case: {reach.seen}"
