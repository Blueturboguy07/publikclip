"""MV1 to MV6: music-path clips only for music or gaming campaigns (spec only).

Written from ROUND-SPEC.md and the call shapes of the existing verdict suites, without reading anything under
autoclip/src.

  Truth table (amended spec): music_ok(c) iff campaign_lane(c) == "gaming" or c.kind == "music".
       lane music + kind clipping: gated.   lane music + kind music: allowed.   lane gaming + any kind: allowed.
       lane general or sports + kind music: allowed.   lane general, sports or music + kind clipping, ugc,
       app_promo or logo: gated.
  MV1  for a gated campaign, a clip entry the engine marks as music (score mode "music", or the placeholder
       summary) is not kept: no clip row, no file in the ready pool.
  MV2  allowed campaigns keep every entry; speech entries are kept for every campaign.
  MV3  a mixed source keeps its speech entries and drops its music entries; the source counts as clipped.
  MV4  a source whose every entry is dropped ends with clip.NoSpeech ("no dialogue for this campaign"), is set aside
       with no fault signature, and the pass goes on to the next source. The marker is in
       types.SOURCE_VERDICT_MARKERS.
  MV5  kept + dropped = entries returned; dropped = music entries when not music_ok.
  MV6  one info log event per source with a dropped entry: stage "clip", message
       "music-path clips dropped: campaign is not music or gaming", campaign_id, source id, count.

Only the publikclip subprocess is faked (the fake of test_source_verdicts.py, extended so score.json can carry a mode
per clip); everything else runs for real.

Entry codes of the fake engine ("clips:<codes>", one letter per clip entry):
  S  speech entry: normal summary, no mode
  M  music entry: mode "music" and the placeholder summary
  m  music entry: mode "music", normal summary
  P  music entry: placeholder summary only, no mode
"""
from __future__ import annotations

import json
import subprocess  # noqa: F401  (the fake publikclip replaces subprocess.Popen)
import zlib
from pathlib import Path

import pytest

from datetime import timedelta

from conftest import iso, make_campaign
from loopkit import neutralize_stages
from loopkit import utcnow  # noqa: F401  (importing it installs the fixed midday clock the loop suites need)

# the whole fake publikclip world of the source verdict suite (fixtures are re-exported on purpose)
from test_source_verdicts import (  # noqa: F401
    FakePublikclip, _plenty_of_disk, drain, fail_clip, kv, log_records, loop, nospeech_keys, now, pk,
    render_muted, sh, signatures, use_settings)

PLACEHOLDER = "Music moment: the most intense stretch of the song."
SPEECH_SUMMARY = "He quit a six figure job for this one idea"
MARKER = "no dialogue for this campaign"
DROP_EVENT = "music-path clips dropped: campaign kind is not music"
LANES = ["general", "sports", "music", "gaming"]

LANE_TEXT = {
    "gaming": ("Clip the Esports and Gaming Streams",
               "Short highlights from gaming and esports streams: clutch plays and big moments."),
    "sports": ("NBA and Football Sports Highlights",
               "Clip big plays and live sports highlights from NBA basketball and football games."),
    "music": ("Clip the Daily Music and Podcast Show",
              "Clip the best moments of the music and podcast episode and add captions."),
    "general": ("Everyday Creator Story Compilation",
                "Clip funny reaction moments and everyday stories with captions and a hook."),
}

MUSIC_CODES = set("MmP")


# ----------------------------------------------------------------------------------------------------------
# the definitions of the spec, written out as plain functions
# ----------------------------------------------------------------------------------------------------------
def music_ok(lane: str, kind: str) -> bool:
    return kind == "music"


def expected_kept(codes: str, lane: str, kind: str) -> str:
    return codes if music_ok(lane, kind) else "".join(c for c in codes if c not in MUSIC_CODES)


def expected_dropped(codes: str, lane: str, kind: str) -> int:
    return 0 if music_ok(lane, kind) else sum(1 for c in codes if c in MUSIC_CODES)


# ----------------------------------------------------------------------------------------------------------
# the fake engine: publikclip that returns entries with a chosen mode
# ----------------------------------------------------------------------------------------------------------
def entry_bytes(sha: str, i: int, code: str) -> bytes:
    return f"video:{sha}:{i}:{code}".encode()


class ModeFake(FakePublikclip):
    """Adds "clips:<codes>" to the behaviours of the stock fake (every other behaviour is the stock one)."""

    def _script(self, sha: str, how: str):
        if not how.startswith("clips:"):
            return super()._script(sha, how)
        codes = how.split(":", 1)[1]
        job = self.jobs / sha
        job.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"event": "job", "dir": str(job)}),
                 json.dumps({"event": "progress", "stage": "transcribe", "message": "done"})]
        base = zlib.crc32(sha.encode()) % 5000
        outputs, scores = [], []
        for i, code in enumerate(codes):
            mp4 = job / f"clip{i}.mp4"
            mp4.write_bytes(entry_bytes(sha, i, code))
            outputs.append({"clip": i, "path": str(mp4), "duration": 32.0, "score": 80.0 - i,
                            "best_platform": "instagram", "originality": ["context_card"],
                            "caption_preset": "bold", "card_style": "a", "phash": f"ph-{sha}-{i}",
                            "segments": [{"start": base + 40.0 * i, "end": base + 40.0 * i + 32.0}]})
            summary = PLACEHOLDER if code in "MP" else f"{SPEECH_SUMMARY} number{i} of {sha}"
            entry = {"summary": summary}
            if code in "Mm":
                entry["mode"] = "music"
            scores.append(entry)
        (job / "render.json").write_text(json.dumps({"outputs": outputs}))
        (job / "score.json").write_text(json.dumps({"clips": scores}))
        lines.append(json.dumps({"event": "result", "ok": True}))
        return lines, 0


@pytest.fixture
def engine(monkeypatch, tmp_path):
    fake = ModeFake(tmp_path, None, "ok")
    monkeypatch.setattr(subprocess, "Popen", fake)
    return fake


# ----------------------------------------------------------------------------------------------------------
# a fleet with an account of every lane (the stock one has only podcast accounts, which would never be offered a
# gaming, sports or general campaign), and the real clip stage over the fake engine
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def env(make_env, monkeypatch, public, tmp_path):
    import autoclip.clip as clipmod

    public.result = False
    created = (utcnow() - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0)
    niches = ["podcasts", "gaming and esports", "sports", "general"]
    accounts = [{"id": f"ig{i}", "platform": "instagram", "niche": n, "created_at": iso(created)}
                for i, n in enumerate(niches)]
    e = make_env(accounts)
    real_clip_run = clipmod.run
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    use_settings(e, top_n_campaigns=10)
    wt = tmp_path / "publikclip-worktree"
    (wt / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(wt))
    return e


# ----------------------------------------------------------------------------------------------------------
# campaigns and sources
# ----------------------------------------------------------------------------------------------------------
def save_joined(env, c, score: float = 50.0):
    from autoclip import db

    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=?, score=? WHERE id=?", ("joined", score, c.id))
    env.conn.commit()
    return db.get_campaign(env.conn, c.id)


def add_lane_campaign(env, cid: str, lane: str, kind: str = "clipping", score: float = 50.0):
    from autoclip import niche

    title, brief = LANE_TEXT[lane]
    c = make_campaign(id=cid, source="contentrewards", url=f"https://www.contentrewards.example/c/{cid}",
                      title=title, brief_text=brief, kind=kind, score_factors={"niche": lane})
    stored = save_joined(env, c, score)
    assert niche.campaign_lane(stored) == lane, "the test campaign must really be of the lane it claims"
    assert stored.kind == kind
    return stored


def add_source(env, cid: str) -> str:
    n = env.rows("SELECT count(*) FROM sources WHERE campaign_id=?", (cid,))[0][0]
    sha = f"{cid}-s{n}"
    env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                     (sha, cid, f"/tmp/autoclip-{sha}.mp4", "2026-12-01T00:00:00+00:00"))
    env.conn.commit()
    return sha


class Outcome:
    """What one source did. Entries kept are read from the unique bytes of each clip file."""

    def __init__(self, env, cid: str, sha: str, codes: str, records=None, error=None) -> None:
        self.env, self.cid, self.sha, self.codes = env, cid, sha, codes
        self.records, self.error = records, error

    @property
    def rows(self) -> list[tuple]:
        return self.env.rows("SELECT id, path FROM clips WHERE source_sha256=?", (self.sha,))

    def _paths(self) -> list[str]:
        if self.records is not None:
            return [str(r.path) for r in self.records]
        return [path for _id, path in self.rows]

    @property
    def kept_count(self) -> int:
        return len(self._paths())

    def kept_codes(self) -> str:
        found = []
        for path in self._paths():
            p = Path(path)
            assert p.exists(), f"a stored clip must have its file: {p}"
            _v, sha, i, code = p.read_bytes().decode().split(":")
            assert sha == self.sha
            found.append((int(i), code))
        return "".join(c for _i, c in sorted(found))

    def stored_codes(self) -> list[str]:
        """Entry codes of the clip rows in the database (empty when the clip stage alone does not store)."""
        out = []
        for _id, path in self.rows:
            out.append(Path(path).read_bytes().decode().split(":")[3])
        return out

    def pool_codes(self) -> list[str]:
        """Entry codes of every small file of this source found anywhere under the autoclip home."""
        out = []
        for p in self.env.home.rglob("*"):
            try:
                if p.is_file() and p.stat().st_size < 200:
                    txt = p.read_bytes().decode()
                    if txt.startswith(f"video:{self.sha}:"):
                        out.append(txt.split(":")[3])
            except (OSError, UnicodeDecodeError):
                continue
        return out

    def drop_events(self) -> list[dict]:
        return [r for r in log_records(self.env) if r.get("msg") == DROP_EVENT]

    def my_drop_events(self) -> list[dict]:
        return [r for r in self.drop_events() if self.sha in json.dumps(r, default=str)]

    def dropped_count(self) -> int:
        evs = self.my_drop_events()
        assert len(evs) <= 1, f"at most one drop event per source, got {evs}"
        return int(evs[0].get("count")) if evs else 0


def run_source(env, loop, engine, camp, codes: str) -> Outcome:
    """One new source of the campaign, with the entries the engine returns for it, run by the loop's heavy job."""
    sha = add_source(env, camp.id)
    engine.behaviours[sha] = f"clips:{codes}"
    n_before = len(engine.calls)
    loop.heavy_job(env.cfg)
    assert engine.calls[n_before:] == [sha], f"the heavy job must clip exactly the new source, got {engine.calls}"
    return Outcome(env, camp.id, sha, codes)


def run_step(env, engine, camp, codes: str) -> Outcome:
    """The clip step alone (clip.run), for campaign kinds the loop does not offer a source of."""
    import autoclip.clip as clip
    from autoclip.types import Source

    sha = add_source(env, camp.id)
    engine.behaviours[sha] = f"clips:{codes}"
    src = Source(campaign_id=camp.id, path=f"/tmp/autoclip-{sha}.mp4", sha256=sha)
    try:
        records = clip.run(env.conn, env.cfg, src, camp)
    except clip.NoSpeech as exc:
        return Outcome(env, camp.id, sha, codes, records=[], error=exc)
    return Outcome(env, camp.id, sha, codes, records=list(records or []))


# the truth table of the amended spec: (lane, kind) -> music_ok
GATED = [(lane, kind) for lane in LANES for kind in ("clipping", "ugc", "app_promo", "logo")]
ALLOWED = [(lane, "music") for lane in LANES]
TABLE = [(l, k, False) for l, k in GATED] + [(l, k, True) for l, k in ALLOWED]


def _ids(pairs):
    return [f"{l}-{k}" for l, k in pairs]


def test_the_truth_table_agrees_with_the_spec_definition():
    for lane, kind, ok in TABLE:
        assert music_ok(lane, kind) is ok, (lane, kind)
    assert len(TABLE) == len(set((l, k) for l, k, _ in TABLE))


# ==========================================================================================================
# MV1: the gate
# ==========================================================================================================
@pytest.mark.parametrize("lane", ["general", "sports", "music"])
@pytest.mark.parametrize("codes", ["SM", "Sm", "SP", "SMmP", "MS"])
def test_mv1_music_entries_are_dropped_for_a_gated_clipping_campaign(env, loop, engine, lane, codes):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, codes)

    want = expected_kept(codes, lane, "clipping")
    assert out.kept_codes() == want
    assert out.kept_count == len(want)
    assert set(out.pool_codes()) <= set("S"), f"no music entry may stay in the ready pool: {out.pool_codes()}"


@pytest.mark.parametrize("lane", ["general", "sports", "music"])
@pytest.mark.parametrize("code", ["M", "m", "P"])
def test_mv1_each_way_of_being_a_music_entry_counts(env, loop, engine, lane, code):
    """Mode music with the placeholder, mode music alone and the placeholder alone are all music entries."""
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, "S" + code)
    assert out.kept_codes() == "S"
    assert code not in "".join(out.pool_codes())


@pytest.mark.parametrize("lane", ["general", "sports", "music"])
def test_mv1_a_dropped_entry_is_never_posted_or_submitted(env, loop, engine, lane):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, "SMS")
    assert out.kept_codes() == "SS"
    assert env.rows("SELECT count(*) FROM posts") == [(0,)]
    assert env.rows("SELECT count(*) FROM submissions") == [(0,)]


@pytest.mark.parametrize("lane, kind, ok", TABLE, ids=[f"{l}-{k}" for l, k, _ in TABLE])
def test_mv1_truth_table_for_every_lane_and_kind(env, engine, lane, kind, ok):
    """MV1 and MV2 over the whole table, on the clip step itself."""
    camp = add_lane_campaign(env, "cr-a", lane, kind)
    out = run_step(env, engine, camp, "SMmPS")

    assert out.error is None
    assert out.kept_codes() == expected_kept("SMmPS", lane, kind)
    assert out.kept_count == (5 if ok else 2)
    assert set(out.stored_codes()) <= set(out.kept_codes()), "no row may exist for a dropped entry"
    if not ok:
        assert set(out.pool_codes()) <= set("S")


@pytest.mark.parametrize("lane, kind", GATED, ids=_ids(GATED))
def test_mv1_a_gated_campaign_with_only_music_entries_is_a_verdict_on_the_clip_step(env, engine, lane, kind):
    import autoclip.clip as clip

    camp = add_lane_campaign(env, "cr-a", lane, kind)
    out = run_step(env, engine, camp, "MmP")
    assert isinstance(out.error, clip.NoSpeech), "all entries dropped: the clip step ends with NoSpeech"
    assert MARKER in str(out.error).lower()
    assert out.rows == []


@pytest.mark.parametrize("lane, kind", ALLOWED, ids=_ids(ALLOWED))
def test_mv1_an_allowed_campaign_with_only_music_entries_clips_them_all(env, engine, lane, kind):
    camp = add_lane_campaign(env, "cr-a", lane, kind)
    out = run_step(env, engine, camp, "MmP")
    assert out.error is None
    assert out.kept_codes() == "MmP"


# ==========================================================================================================
# MV2: unchanged where allowed
# ==========================================================================================================
@pytest.mark.parametrize("codes", ["MM", "SM", "mP", "SMmP"])
def test_mv2_a_music_kind_campaign_keeps_every_entry(env, engine, codes):
    camp = add_lane_campaign(env, "cr-a", "music", "music")
    out = run_step(env, engine, camp, codes)

    assert out.error is None
    assert out.kept_codes() == codes
    assert out.kept_count == len(codes)
    assert out.my_drop_events() == []


@pytest.mark.parametrize("lane, kind", [(l, k) for l in LANES for k in ("clipping", "music", "ugc")],
                         ids=[f"{l}-{k}" for l in LANES for k in ("clipping", "music", "ugc")])
def test_mv2_speech_entries_are_handled_as_today_for_every_campaign(env, engine, lane, kind):
    camp = add_lane_campaign(env, "cr-a", lane, kind)
    out = run_step(env, engine, camp, "SS")
    assert out.error is None
    assert out.kept_codes() == "SS"
    assert out.my_drop_events() == []


def test_mv2_the_ordinary_ok_fake_still_clips_two_clips_for_a_general_campaign(env, loop, pk):
    camp = add_lane_campaign(env, "cr-a", "general", "clipping")
    sha = add_source(env, camp.id)
    pk({sha: "ok"})
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{sha}") == "2"
    assert len(env.rows("SELECT id FROM clips WHERE source_sha256=?", (sha,))) == 2


# ==========================================================================================================
# MV3: mixed source
# ==========================================================================================================
@pytest.mark.parametrize("lane", ["general", "sports", "music"])
def test_mv3_a_mixed_source_keeps_speech_drops_music_and_counts_as_clipped(env, loop, engine, lane):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, "SMSm")

    assert out.kept_codes() == "SS"
    assert kv(env, f"clipped:{out.sha}") not in (None, "0", ""), "the source counts as clipped"
    assert kv(env, f"nospeech:{out.sha}") is None, "a source that kept clips is not a verdict"
    assert fail_clip(env) == {} and signatures(env) == []
    assert out.dropped_count() == 2


def test_mv3_a_mixed_source_leaves_the_campaign_with_clips_and_no_verdict_for_the_next_source(env, loop, engine):
    camp = add_lane_campaign(env, "cr-a", "general", "clipping")
    first = run_source(env, loop, engine, camp, "SM")
    second = run_source(env, loop, engine, camp, "SS")
    assert first.kept_codes() == "S" and second.kept_codes() == "SS"
    assert nospeech_keys(env) == set()


# ==========================================================================================================
# MV4: all dropped is a verdict about the source
# ==========================================================================================================
def test_mv4_the_marker_is_in_the_verdict_markers_of_types():
    from autoclip import types

    markers = [m.lower() for m in types.SOURCE_VERDICT_MARKERS]
    assert MARKER in markers


def test_mv4_the_old_markers_are_still_in_the_list():
    from autoclip import types

    markers = " | ".join(m.lower() for m in types.SOURCE_VERDICT_MARKERS)
    for old in ("no speech was found", "no candidate moments found"):
        assert old in markers


@pytest.mark.parametrize("lane", ["general", "sports", "music"])
@pytest.mark.parametrize("codes", ["M", "MM", "Mm", "PPP", "mMP"])
def test_mv4_a_source_of_only_music_entries_ends_with_nospeech_and_the_marker(env, engine, lane, codes):
    import autoclip.clip as clip

    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_step(env, engine, camp, codes)
    assert isinstance(out.error, clip.NoSpeech)
    assert isinstance(out.error, clip.SourceVerdict)
    assert not isinstance(out.error, clip.NoUsableClip)
    assert MARKER in str(out.error).lower()
    assert out.rows == []


@pytest.mark.parametrize("lane", ["general", "sports", "music"])
def test_mv4_the_loop_sets_the_source_aside_with_no_fault_and_goes_on_to_the_next_source(env, loop, sh, engine, lane):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    bad, good = add_source(env, camp.id), add_source(env, camp.id)
    engine.behaviours[bad] = "clips:MM"
    engine.behaviours[good] = "clips:SS"

    loop.heavy_job(env.cfg)

    assert engine.calls == [bad]
    assert kv(env, f"nospeech:{bad}") == "1"
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    assert env.rows("SELECT id FROM clips WHERE source_sha256=?", (bad,)) == []

    loop.heavy_job(env.cfg)
    assert engine.calls == [bad, good]
    assert kv(env, f"clipped:{good}") == "2"
    assert len(env.rows("SELECT id FROM clips WHERE source_sha256=?", (good,))) == 2


@pytest.mark.parametrize("n", [3, 5])
def test_mv4_many_all_music_sources_in_a_row_never_mute_the_render_lane(env, loop, sh, engine, now, n):
    camp = add_lane_campaign(env, "cr-a", "general", "clipping")
    shas = [add_source(env, camp.id) for _ in range(n)]
    for s in shas:
        engine.behaviours[s] = "clips:MM"
    drain(env, loop, now)

    assert sorted(engine.calls) == sorted(shas), "every source is tried exactly once"
    assert nospeech_keys(env) == set(shas)
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "a verdict source is never picked again"


def test_mv4_the_verdict_text_reaches_the_log_of_the_skipped_source(env, loop, engine):
    camp = add_lane_campaign(env, "cr-a", "general", "clipping")
    out = run_source(env, loop, engine, camp, "MM")
    text = "\n".join(json.dumps(r, default=str).lower() for r in log_records(env))
    assert MARKER in text
    assert out.sha in text


def test_mv4_a_gaming_clipping_campaign_with_only_music_entries_is_also_set_aside(env, loop, engine):
    camp = add_lane_campaign(env, "cr-a", "gaming", "clipping")
    out = run_source(env, loop, engine, camp, "MM")
    assert nospeech_keys(env) == {out.sha}
    assert out.kept_codes() == ""


# the real data case: a speaker campaign whose lane comes out "music" with kind "clipping"
def speaker_campaign(env, cid="cr-speaker"):
    from autoclip import niche

    c = make_campaign(id=cid, source="contentrewards", url=f"https://www.contentrewards.example/c/{cid}",
                      title="Clip the Daily Podcast",
                      brief_text="Clip the best moments of the podcast episode and add captions.", kind="clipping")
    stored = save_joined(env, c)
    assert niche.campaign_lane(stored) == "music", "on real data a speaker or podcast campaign lands in the music lane"
    assert stored.kind == "clipping"
    return stored


def test_mv4_real_data_a_speaker_campaign_in_the_music_lane_ends_in_the_verdict_on_the_clip_step(env, engine):
    import autoclip.clip as clip

    camp = speaker_campaign(env)
    out = run_step(env, engine, camp, "MmM")
    assert isinstance(out.error, clip.NoSpeech)
    assert MARKER in str(out.error).lower()
    assert out.rows == []


def test_mv4_real_data_a_speaker_campaign_in_the_music_lane_sets_the_source_aside_in_the_loop(env, loop, sh, engine):
    camp = speaker_campaign(env)
    bad, good = add_source(env, camp.id), add_source(env, camp.id)
    engine.behaviours[bad] = "clips:MmM"
    engine.behaviours[good] = "clips:SS"

    loop.heavy_job(env.cfg)

    assert engine.calls == [bad]
    assert kv(env, f"nospeech:{bad}") == "1"
    assert env.rows("SELECT id FROM clips WHERE source_sha256=?", (bad,)) == []
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    text = "\n".join(json.dumps(r, default=str).lower() for r in log_records(env))
    assert MARKER in text
    loop.heavy_job(env.cfg)
    assert engine.calls == [bad, good]
    assert kv(env, f"clipped:{good}") == "2"


def test_mv4_real_data_the_same_speaker_source_with_a_music_kind_is_kept(env, engine):
    from autoclip import niche

    c = make_campaign(id="cr-artist", source="contentrewards", url="https://www.contentrewards.example/c/cr-artist",
                      title="Clip the Daily Podcast", brief_text="Clip the best moments of the podcast episode.",
                      kind="music")
    camp = save_joined(env, c)
    assert niche.campaign_lane(camp) == "music"
    out = run_step(env, engine, camp, "MmM")
    assert out.error is None and out.kept_codes() == "MmM"


# ==========================================================================================================
# MV5: count
# ==========================================================================================================
@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("codes", ["SSMM", "SMS", "MMM", "SSS", "mSP"])
def test_mv5_kept_plus_dropped_is_the_number_of_entries_through_the_loop(env, loop, engine, lane, codes):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, codes)

    dropped = out.dropped_count()
    assert dropped == expected_dropped(codes, lane, "clipping")
    assert out.kept_count + dropped == len(codes)
    assert out.kept_codes() == expected_kept(codes, lane, "clipping")


@pytest.mark.parametrize("lane, kind, ok", TABLE, ids=[f"{l}-{k}" for l, k, _ in TABLE])
def test_mv5_kept_plus_dropped_on_the_clip_step_for_every_lane_and_kind(env, engine, lane, kind, ok):
    camp = add_lane_campaign(env, "cr-a", lane, kind)
    out = run_step(env, engine, camp, "SMSmP")
    assert out.error is None
    assert out.kept_count + out.dropped_count() == 5
    assert out.dropped_count() == expected_dropped("SMSmP", lane, kind)


# ==========================================================================================================
# MV6: the log event
# ==========================================================================================================
@pytest.mark.parametrize("lane", ["general", "sports", "music"])
@pytest.mark.parametrize("codes, count", [("SM", 1), ("SMmP", 3), ("MM", 2), ("PPPS", 3)])
def test_mv6_one_info_event_per_source_with_the_ids_and_the_count(env, loop, engine, lane, codes, count):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    out = run_source(env, loop, engine, camp, codes)

    evs = out.my_drop_events()
    assert len(evs) == 1, f"exactly one event for the source: {evs}"
    ev = evs[0]
    assert ev.get("stage") == "clip"
    assert ev.get("level") == "info"
    assert ev.get("msg") == DROP_EVENT
    assert ev.get("campaign_id") == "cr-a"
    assert out.sha in json.dumps(ev, default=str)
    assert ev.get("count") == count


def test_mv6_two_sources_with_drops_give_two_events(env, loop, engine):
    camp = add_lane_campaign(env, "cr-a", "general", "clipping")
    a = run_source(env, loop, engine, camp, "SM")
    b = run_source(env, loop, engine, camp, "SMM")
    assert len(a.drop_events()) == 2
    assert a.dropped_count() == 1 and b.dropped_count() == 2


@pytest.mark.parametrize("lane, kind", ALLOWED, ids=_ids(ALLOWED))
def test_mv6_no_event_when_nothing_is_dropped_for_an_allowed_campaign(env, engine, lane, kind):
    camp = add_lane_campaign(env, "cr-a", lane, kind)
    run_step(env, engine, camp, "SMM")
    assert [r for r in log_records(env) if r.get("msg") == DROP_EVENT] == []


@pytest.mark.parametrize("lane", ["general", "sports", "music"])
def test_mv6_no_event_for_a_speech_only_source(env, loop, engine, lane):
    camp = add_lane_campaign(env, "cr-a", lane, "clipping")
    run_source(env, loop, engine, camp, "SSS")
    assert [r for r in log_records(env) if r.get("msg") == DROP_EVENT] == []
