"""Offline TV1 through TV10 contract tests for Twitch and Kick sources."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import shutil
import subprocess

import httpx
import pytest
import yt_dlp
from yt_dlp.utils import DownloadError
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from autoclip import cli, clip, config, fetch, loop, vod
from autoclip.research import allowed, rank
from conftest import make_campaign

pytestmark = pytest.mark.allow_ffmpeg

CHANNEL = "riverlab"
TWITCH = "https://www.twitch.tv"
KICK = "https://kick.com"
VIDEO_ID = "104729"
VIDEO = f"{TWITCH}/videos/{VIDEO_ID}"
UUID = "177503bb-e423-4b55-af69-cde52aad0d2e"
PUBLISHED = "2026-11-29T14:00:00Z"
DURATION = 54_000
FORMAT = "bv*[height<=1080]+ba/b[height<=1080]/b"
FORBIDDEN = {
    "cookiefile", "cookiesfrombrowser", "username", "password", "proxy",
    "videopassword", "netrc", "usenetrc", "twofactor",
}
TYPED_ERRORS = {
    "sub_only", "deleted_or_expired", "still_live", "all_muted", "no_vods",
    "age_gated", "rate_limited", "unsupported", "network",
}
NO_SHRINK_PHASES = (Phase.explicit, Phase.reuse, Phase.generate)
PROPERTY = settings(
    max_examples=12, deadline=None, database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
FAST_FAIL_PROPERTY = settings(
    max_examples=12, deadline=None, database=None,
    phases=NO_SHRINK_PHASES,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def edges(nodes):
    return {"edges": [{"node": node} for node in nodes]}


def twitch_video(video_id=VIDEO_ID, *, day=29, owner=CHANNEL, **fields):
    return {
        "id": str(video_id), "title": "The canyon final", "lengthSeconds": DURATION,
        "publishedAt": f"2026-11-{day:02d}T14:00:00Z", "createdAt": PUBLISHED,
        "owner": {"id": "48", "login": owner, "displayName": "RiverLab"},
        "viewCount": 800, "broadcastType": "ARCHIVE", "status": "RECORDED",
        "game": {"name": "Canyon Rally"}, **fields,
    }


def twitch_clip(slug, offset, views, day=29, *, broadcaster=None, video_id=VIDEO_ID, **fields):
    node = {
        "slug": slug, "title": "The final jump", "durationSeconds": 28,
        "viewCount": views, "videoOffsetSeconds": offset, "video": {"id": str(video_id)},
        "createdAt": f"2026-11-{day:02d}T14:00:00Z", "game": {"name": "Canyon Rally"},
    }
    if broadcaster is not None:
        node["broadcaster"] = {"id": "99", "login": broadcaster, "displayName": broadcaster}
    node.update(fields)
    return node


def kick_video(uuid_val=UUID, *, day=29, owner=CHANNEL, views=800, **fields):
    item = {
        "id": 1001, "session_title": "The canyon final",
        "created_at": f"2026-11-{day:02d}T14:00:00Z",
        "duration": DURATION * 1000, "is_live": False, "views": views,
        "channel": {"slug": owner, "user": {"username": owner}},
        "video": {
            "uuid": uuid_val, "views": views,
            "created_at": f"2026-11-{day:02d}T14:00:00Z",
        },
    }
    item.update(fields)
    return item


def kick_clip(cid, *, day=29, owner=CHANNEL, views=120, **fields):
    item = {
        "id": cid, "title": "The final jump", "duration": 28, "views": views,
        "created_at": f"2026-11-{day:02d}T14:00:00Z",
        "channel": {"slug": owner, "username": owner},
        "is_live": False,
    }
    item.update(fields)
    return item


@dataclass
class PublicStream:
    """Public response envelopes observed at the GraphQL, REST and yt-dlp boundaries."""

    media: tuple[Path, ...]
    video: dict | None = field(default_factory=twitch_video)
    videos: dict[str, dict] = field(default_factory=dict)
    archives: list = field(default_factory=list)
    highlights: list = field(default_factory=list)
    clips: list = field(default_factory=list)
    chat: dict = field(default_factory=dict)
    kick_items: list = field(default_factory=list)
    kick_clips: list = field(default_factory=list)
    kick_live: bool = False
    refusal: tuple[str, int] | None = None
    elapsed: float = 0.0
    odd: object = None
    other_media: dict[str, tuple[str, int]] = field(default_factory=dict)
    downloaded_sizes: tuple[int, ...] = ()
    predicted_size: int | None = None
    predicted_sizes_by_url: dict[str, int] = field(default_factory=dict)
    events: list = field(default_factory=list)
    download_urls: list[str] = field(default_factory=list)
    download_plan: list[dict] = field(default_factory=list)

    def sleep(self, delay):
        self.elapsed += delay

    def http(self, request):
        assert not ({"authorization", "cookie", "proxy-authorization", "x-api-key"}
                    & set(request.headers))
        host = request.url.host
        assert host in {"gql.twitch.tv", "kick.com", "web.kick.com"}
        if host == "gql.twitch.tv":
            body = json.loads(request.content)
            payloads = []
            for operation in body:
                variables = operation["variables"]
                if "offset" in variables:
                    stage = "chat"
                    offset = variables["offset"]
                    messages = self.chat.get(offset)
                    comments = None if messages is None else edges([
                        {"contentOffsetSeconds": offset + i / 10,
                         "message": {"fragments": [{"text": msg}]}}
                        for i, msg in enumerate(messages)
                    ])
                    payloads.append({"data": {"video": {"comments": comments}}})
                elif "login" in variables:
                    stage = "channel" if "nVod" in variables else "clips"
                    payloads.append({"data": {"user": {
                        "id": "48", "login": variables["login"], "displayName": "RiverLab",
                        "stream": {"id": "900", "title": "Live now"} if self.kick_live else None,
                        "archives": edges(self.archives), "highlights": edges(self.highlights),
                        "clipsWeek": edges(self.clips[:1]), "clipsMonth": edges(self.clips),
                    }}})
                else:
                    stage = "metadata"
                    vid = str(variables["id"])
                    if vid in self.videos:
                        node = self.videos[vid]
                    else:
                        node = self.video if vid == VIDEO_ID else None
                    payloads.append({"data": {"video": node}})
            payload = payloads
        else:
            path = request.url.path
            if path == f"/api/v2/channels/{CHANNEL}":
                stage = "channel"
                payload = {
                    "id": 47, "slug": CHANNEL, "user_id": 48, "user": {"username": "RiverLab"},
                    "livestream": {"id": 900, "is_live": True} if self.kick_live else None,
                }
            elif path.endswith("/videos"):
                stage, payload = "archives", self.kick_items
            elif path.endswith("/clips"):
                stage = "clips"
                payload = {"clips": self.kick_clips, "data": {"clips": self.kick_clips}, "nextCursor": None}
            else:
                pytest.fail(f"Unexpected public REST route {request.url}")
        self.events.append(("http", stage, self.elapsed, str(request.url)))
        if self.refusal and stage == self.refusal[0]:
            return httpx.Response(self.refusal[1], json={"message": "Request refused"})
        if self.odd is not None and stage in {"channel", "metadata"}:
            return httpx.Response(200, json=self.odd)
        return httpx.Response(200, json=payload)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.http))

    def ydl(self, opts):
        assert not FORBIDDEN.intersection(opts), opts
        stream = self

        class Extractor:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def extract_info(self, url, download=True):
                media_info = (
                    (VIDEO_ID, stream.video.get("lengthSeconds", DURATION))
                    if url == VIDEO and stream.video is not None
                    else stream.other_media.get(url)
                )
                if not download:
                    stream.events.append(("extract", url))
                if media_info is None:
                    if download:
                        pytest.fail(f"unauthorized download: {url}")
                    raise DownloadError("This video is no longer available")
                media_id, duration = media_info
                info = {
                    "id": media_id, "title": "The canyon final", "duration": duration,
                    "uploader_id": CHANNEL, "uploader": "RiverLab", "ext": "mp4",
                    "webpage_url": url, "availability": "public", "live_status": "was_live",
                    "formats": [
                        {"format_id": "1080p", "height": 1080, "vcodec": "avc1", "acodec": "mp4a"},
                    ],
                }
                pred = stream.predicted_sizes_by_url.get(url, stream.predicted_size)
                if pred is not None:
                    projected = pred * duration // 240
                    bitrate = pred * 8 / 240 / 1000
                    info.update(filesize_approx=projected, tbr=bitrate)
                    info["formats"][0].update(filesize_approx=projected, tbr=bitrate)
                if download:
                    ranges = opts.get("download_ranges")
                    windows = list(ranges(info, self)) if ranges else []
                    index = len(stream.downloads)
                    output = Path(opts["outtmpl"].replace("%(ext)s", "mp4"))
                    stream.events.append(("media", windows, opts, output))
                    stream.download_urls.append(url)
                    step = stream.download_plan[index] if index < len(stream.download_plan) else None
                    if step is not None and step.get("error"):
                        partial_bytes = int(step.get("partial_bytes") or 0)
                        suffix = step.get("partial_suffix", ".part")
                        if partial_bytes > 0:
                            part_path = Path(f"{output}{suffix}") if suffix else output
                            part_path.parent.mkdir(parents=True, exist_ok=True)
                            with part_path.open("wb") as fp:
                                fp.truncate(partial_bytes)
                        raise DownloadError(step["error"])
                    media_src = (
                        step["media_path"]
                        if step is not None and "media_path" in step
                        else stream.media[index % len(stream.media)]
                    )
                    shutil.copyfile(media_src, output)
                    target_size = (
                        step.get("size")
                        if step is not None and step.get("size") is not None
                        else (stream.downloaded_sizes[index] if index < len(stream.downloaded_sizes) else None)
                    )
                    if target_size is not None:
                        # Sparse, including a real MP4 header and streams. Allocates only a few blocks.
                        with output.open("r+b") as fp:
                            fp.truncate(int(target_size))
                    if step is not None and step.get("extra_suffixes"):
                        for suf in step["extra_suffixes"]:
                            extra = Path(f"{output}{suf}")
                            extra.write_bytes(b"sidecar")
                    info["requested_downloads"] = [{"filepath": str(output)}]
                    info["_filename"] = str(output)
                return info

            def download(self, urls):
                for url in urls:
                    self.extract_info(url)
                return 0

            def prepare_filename(self, info):
                return info["_filename"]

            def report_warning(self, message):
                pytest.fail(message)

        return Extractor()

    @property
    def downloads(self):
        return [event for event in self.events if event[0] == "media"]

    def install(self, monkeypatch):
        # Replace the public client construction at the same boundary used by dependency injection.
        monkeypatch.setattr(vod, "_default_http_client", self.client)
        monkeypatch.setattr(yt_dlp, "YoutubeDL", self.ydl)

    def download(self, folder, **kw):
        with self.client() as client:
            return vod.download_url(
                VIDEO, folder, client=client, ydl_factory=self.ydl, sleep=self.sleep, **kw,
            )


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("vod_media")
    files = []
    for color in ("blue", "red", "green"):
        path = folder / f"{color}.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=36x64:r=1",
            "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "50",
            "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(path),
        ], stdin=subprocess.DEVNULL, check=True)
        files.append(path)
    return tuple(files)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import socket

    def forbid(*_args, **_kwargs):
        pytest.fail("real network access in the offline VOD suite")

    monkeypatch.setattr(socket, "getaddrinfo", forbid)
    monkeypatch.setattr(socket.socket, "connect", forbid)


def call_cli(capsys, *args):
    result = cli.main(list(args))
    output = capsys.readouterr().out
    assert output.strip(), (args, result)
    return result, json.loads(output)


def signals(*, duration=3600, chat=(), clips=(), muted=(), chapters=()):
    meta = vod.VodMeta("twitch", VIDEO_ID, VIDEO, "The canyon final", CHANNEL,
                       "RiverLab", duration, PUBLISHED, PUBLISHED, "Canyon Rally")
    return vod.VodSignals(meta, tuple(clips), tuple(chat), tuple(chapters), tuple(muted),
                          bool(chat), "" if chat else "No chat replay")


def ranges_of(stream):
    windows = []
    for _, requested, _opts, _path in stream.downloads:
        assert len(requested) == 1, requested
        windows.append((requested[0]["start_time"], requested[0]["end_time"]))
    return windows


def bounded(windows, duration, mute=()):
    assert 1 <= len(windows) <= 3
    assert sum(end - start for start, end in windows) <= 720
    for start, end in windows:
        assert 0 <= start < end <= duration
        assert 45 <= end - start <= 300
        assert all(max(start, a) >= min(end, b) for a, b in mute)
    for (_, end), (start, _) in zip(sorted(windows), sorted(windows)[1:]):
        assert end + 60 <= start


@pytest.mark.parametrize(("url", "platform", "kind", "canonical"), [
    (f"{TWITCH}/RiverLab/video/104729", "twitch", "vod", VIDEO),
    ("https://clips.twitch.tv/CanyonFinal", "twitch", "clip", "https://clips.twitch.tv/CanyonFinal"),
    (f"{TWITCH}/RiverLab/home", "twitch", "channel", f"{TWITCH}/{CHANNEL}"),
    (f"{KICK}/RiverLab/videos/{UUID.upper()}", "kick", "vod", f"{KICK}/{CHANNEL}/videos/{UUID}"),
    (f"{KICK}/RiverLab?clip=clip_CanyonFinal", "kick", "clip", f"{KICK}/{CHANNEL}/clips/clip_CanyonFinal"),
    (f"{KICK}/RiverLab/clips", "kick", "channel", f"{KICK}/{CHANNEL}"),
])
def test_TV1_public_url_forms(url, platform, kind, canonical):
    ref = vod.parse_url(url)
    assert ref is not None
    assert (ref.platform, ref.kind, ref.canonical_url) == (platform, kind, canonical)
    assert fetch.classify(url) == "video_site"
    host = "twitch.tv" if platform == "twitch" else "kick.com"
    assert rank.host_of(url) == host or rank.host_of(url).endswith("." + host)
    ranked = vod.parse_url(rank.canonical_url(url))
    assert ranked and ranked.canonical_url == canonical
    assert allowed.classify(url).kind == ("channel" if kind == "channel" else "video")


@seed(28101)
@PROPERTY
@given(st.sampled_from(["twitch.tv", "kick.com"]),
       st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=12),
       st.sampled_from(["suffix", "prefix", "userinfo", "scheme", "reserved"]))
def test_TV1_property_hostiles(host, label, variant):
    hostile = {
        "suffix": f"https://{host}.{label}.example/{CHANNEL}",
        "prefix": f"https://{label}{host}/{CHANNEL}",
        "userinfo": f"https://{host}@{label}.example/{CHANNEL}",
        "scheme": f"ftp://{host}/{CHANNEL}",
        "reserved": f"https://{host}/settings",
    }[variant]
    assert vod.parse_url(hostile) is None
    assert not vod.is_stream_url(hostile)


def listed(stream, platform="twitch", **limits):
    host = TWITCH if platform == "twitch" else KICK
    with stream.client() as client:
        return vod.list_channel(f"{host}/{CHANNEL}", client=client, sleep=stream.sleep, **limits)


def test_TV2_live_channel_filters_unavailable_and_sorts(media):
    stream = PublicStream(media, kick_live=True)
    stream.archives = [
        twitch_video(10, day=21), twitch_video(11, day=28, status="RECORDING", isLive=True),
        twitch_video(12, day=27, status="PRIVATE", availability="private"),
        twitch_video(13, day=26, status="SUBSCRIBER_ONLY", availability="subscriber_only"),
        twitch_video(14, day=24), twitch_video(15, day=23),
    ]
    stream.highlights = [twitch_video(16, day=11), twitch_video(17, day=24)]
    stream.clips = [
        twitch_clip("QuietMoment", 300, 10), twitch_clip("LoudOld", 1500, 99, day=11),
        twitch_clip("LoudNew", 2100, 99, day=26),
    ]
    listing = listed(stream, max_vods=2, max_highlights=1, max_clips=2)
    assert listing.is_live
    assert [item.item_id for item in listing.vods] == ["14", "15"]
    assert [item.item_id for item in listing.highlights] == ["17"]
    assert [item.item_id for item in listing.clips] == ["LoudNew", "LoudOld"]


@seed(28102)
@PROPERTY
@given(st.lists(st.integers(1, 28), min_size=1, max_size=8, unique=True), st.integers(1, 5))
def test_TV2_property_order_and_caps(media, days, limit):
    stream = PublicStream(media, archives=[twitch_video(day, day=day) for day in days])
    listing = listed(stream, max_vods=limit)
    assert [item.item_id for item in listing.vods] == [
        str(day) for day in sorted(days, reverse=True)[:limit]
    ]
    assert {item.channel for item in listing.vods} == {CHANNEL}


def test_TV2_kick_channel_live_with_no_public_finished_items(media):
    listing = listed(PublicStream(media, kick_live=True), "kick")
    assert listing.is_live and listing.channel == CHANNEL
    assert (listing.vods, listing.highlights, listing.clips) == ([], [], [])
    assert listing.code == "still_live" and listing.reason


def test_TV3_15_hour_url_to_real_files_and_rows(media, make_env, monkeypatch):
    stream = PublicStream(media)
    stream.video["muteInfo"] = {"mutedSegmentConnection": {"nodes": [{"offset": 2950, "duration": 180}]}}
    stream.clips = [
        twitch_clip("QuietRally", 900, 100), twitch_clip("LoudRally", 1800, 100),
        twitch_clip("MutedRally", 3000, 50000),
    ]
    stream.chat = {900: ["nice"], 1800: ["LUL that was wild", "PogChamp"] * 40}
    stream.install(monkeypatch)
    env = make_env()
    campaign = make_campaign(source_footage_urls=[VIDEO])
    env.seed.campaign(campaign)
    sources = fetch.run(env.conn, env.cfg, campaign.id)
    windows = ranges_of(stream)
    assert windows, stream.events
    bounded(windows, DURATION, [(2950, 3130)])
    first_media = next(i for i, event in enumerate(stream.events) if event[0] == "media")
    assert {"metadata", "clips", "chat"} <= {
        e[1] for e in stream.events[:first_media] if e[0] == "http"
    }
    with stream.client() as client:
        inspected = vod.inspect_vod(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
        public = vod.gather_signals(inspected, client=client, sleep=stream.sleep)
    selected = vod.select_stretches(public, music_ok=False)
    assert sorted(windows) == sorted((stretch.start, stretch.end) for stretch in selected)
    top = max(selected, key=lambda stretch: stretch.score)
    assert top.start <= 1800 < top.end, selected
    assert len(sources) == len(windows)
    assert len(env.rows("SELECT sha256 FROM sources WHERE campaign_id=?", (campaign.id,))) == len(windows)
    actual = {}
    for source in sources:
        path = Path(source.path)
        assert path.is_file() and fetch.sha256_file(path) == source.sha256
        meta = fetch.source_meta(env.conn, source.sha256)
        assert (meta["vod_source_id"], meta["vod_duration_s"], meta["origin_url"]) == (
            f"twitch:vod:{VIDEO_ID}", DURATION, VIDEO,
        )
        assert (meta["platform"], meta["channel"], meta["channel_display"], meta["title"],
                meta["category"], meta["published_at"]) == (
            "twitch", CHANNEL, "RiverLab", "The canyon final", "Canyon Rally", PUBLISHED,
        )
        actual[meta["vod_offset_s"]] = meta["vod_end_s"]
        assert all(0 <= hint["start_s"] < hint["end_s"] <= meta["vod_end_s"] - meta["vod_offset_s"]
                   for hint in meta["moment_hints"])
    assert actual == dict(windows)


@seed(28103)
@PROPERTY
@given(st.integers(601, 54_000), st.integers(0, 65))
def test_TV3_property_bounded_no_signal_fallback(duration, unmuted):
    muted = ((float(unmuted), float(duration)),)
    result = vod.select_stretches(signals(duration=duration, muted=muted))
    if unmuted < 45:
        assert result == []
    else:
        bounded([(item.start, item.end) for item in result], duration, muted)


def test_TV4_range_options_keep_both_streams_and_reject_oversize(media, tmp_path):
    stream = PublicStream(media, downloaded_sizes=(600_000_001,))
    stream.clips = [twitch_clip("FirstMoment", 900, 1000), twitch_clip("SecondMoment", 3000, 900)]
    files = stream.download(tmp_path)
    assert stream.downloads
    for _, _, opts, _ in stream.downloads:
        assert opts["format"] == FORMAT and opts["merge_output_format"] == "mp4"
        assert 0 < opts["max_filesize"] <= 600_000_000
    assert not stream.downloads[0][3].exists()
    assert files
    assert sum(p.stat().st_size for p in files) <= 1_500_000_000
    for path in files:
        result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                                capture_output=True, text=True, check=True)
        assert {s["codec_type"] for s in json.loads(result.stdout)["streams"]} == {"video", "audio"}
        assert fetch.video_seconds(path) >= fetch.MIN_SOURCE_SECONDS


def budget_stream(media, size):
    return PublicStream(
        media, predicted_size=size, downloaded_sizes=(size,) * 3,
        clips=[twitch_clip(f"BudgetMoment{i}", 900 + i * 600, 1000 - i) for i in range(3)],
    )


def test_TV4_default_cumulative_cap_stops_before_third_transfer(media, tmp_path):
    stream = budget_stream(media, 550_000_000)
    files = stream.download(tmp_path)
    assert len(files) == 2
    assert sum(path.stat().st_size for path in files) == 1_100_000_000
    assert len(stream.downloads) == 2, [item[2]["max_filesize"] for item in stream.downloads]


@seed(28104)
@FAST_FAIL_PROPERTY
@given(st.integers(300_000_000, 600_000_000), st.integers(4_000_000, 30_000_000), st.integers(0, 2))
def test_TV4_property_does_not_start_a_file_over_remaining_budget(media, tmp_path, size, extra, file_count):
    budget = size * file_count + extra
    stream = budget_stream(media, size)
    folder = tmp_path / f"{size}-{extra}-{file_count}"
    folder.mkdir(exist_ok=True)
    try:
        try:
            files = stream.download(folder, max_total_bytes=budget)
        except vod.VodUnavailable:
            files = []
        spent = sum(path.stat().st_size for path in files)
        assert spent <= budget
        assert len(stream.downloads) <= file_count, (budget, size, len(stream.downloads))
        if file_count:
            assert files
    finally:
        shutil.rmtree(folder)


def test_TV3_public_chat_absent_has_usable_fallback(media, tmp_path):
    stream = PublicStream(media)
    meta = {}
    files = stream.download(tmp_path, meta_out=meta)
    assert files
    assert any(event[:2] == ("http", "chat") for event in stream.events)
    bounded(ranges_of(stream), DURATION)
    assert all(meta[path.resolve()]["chat_available"] is False for path in files)
    with stream.client() as client:
        inspected = vod.inspect_vod(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
        public = vod.gather_signals(inspected, client=client, sleep=stream.sleep, max_chat_probes=2)
    assert not public.chat_available and public.chat_note


@pytest.mark.parametrize("cue", ["chapter", "chat", "near_mute"])
def test_TV5_equally_lively_clean_window_wins(cue):
    clean, flagged = 900, 2250
    probes = [
        vod.ChatProbe(clean, 15, 45, 20, 0, ("PogChamp",)),
        vod.ChatProbe(flagged, 15, 45, 20, 10 if cue == "chat" else 0,
                      ("what song", "dmca") if cue == "chat" else ("PogChamp",)),
    ]
    clips = [vod.ViewerClip("CleanRally", clean, 22, 500),
             vod.ViewerClip("FlaggedRally", flagged, 22, 500)]
    state = signals(
        chat=probes, clips=clips,
        chapters=[vod.Chapter(1980, 2600, "Listening Party")] if cue == "chapter" else [],
        muted=[(2280, 2320)] if cue == "near_mute" else [],
    )
    first = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert first.start <= clean < first.end, (cue, first)
    assert not first.start <= flagged < first.end
    if cue != "near_mute":
        flagged_louder = replace(state, clips=(clips[0], replace(clips[1], view_count=800)))
        first = vod.select_stretches(flagged_louder, music_ok=True, max_stretches=1)[0]
        assert first.start <= flagged < first.end, (cue, first)


@seed(28105)
@PROPERTY
@given(st.integers(600, 1000).map(lambda t: t // 30 * 30),
       st.integers(1900, 2800).map(lambda t: t // 30 * 30), st.integers(100, 5000))
def test_TV5_property_clean_beats_equally_popular_music(clean, music, views):
    state = signals(
        clips=[vod.ViewerClip("CleanRally", clean, 20, views),
               vod.ViewerClip("FlaggedRally", music, 20, views)],
        chapters=[vod.Chapter(music - 180, music + 180, "DJ")],
    )
    first = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert first.start <= clean < first.end, first


@pytest.mark.parametrize(("refusal", "code"), [(None, "deleted_or_expired"), (429, "rate_limited")])
def test_TV6_fetch_reports_refusal_once_and_moves_to_next_source(
    media, make_env, monkeypatch, tmp_path, refusal, code,
):
    stream = PublicStream(media, video=None, refusal=("metadata", refusal) if refusal else None)
    stream.install(monkeypatch)
    local = tmp_path / "next.mp4"
    shutil.copyfile(media[0], local)
    env = make_env()
    camp = make_campaign(source_footage_urls=[VIDEO, str(local)])
    env.seed.campaign(camp)
    with stream.client() as client:
        verdict = vod.check_source_url(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
    assert not verdict.ok and verdict.code == code and verdict.reason
    stream.events.clear()
    sources = fetch.run(env.conn, env.cfg, camp.id)
    assert len(sources) == 1 and sources[0].sha256 == fetch.sha256_file(local)
    reports = "\n".join(path.read_text() for path in env.cfg.logs_dir.glob("*.jsonl"))
    assert reports.count(verdict.reason) == 1, (verdict.reason, reports)
    assert len([event for event in stream.events if event[:2] == ("http", "metadata")]) == 1
    assert not stream.downloads


@seed(28106)
@PROPERTY
@given(st.one_of(st.text(min_size=1, max_size=20), st.integers(), st.lists(st.integers(), max_size=3),
                 st.dictionaries(st.sampled_from(["data", "errors", "redesigned"]), st.integers())))
def test_TV6_property_changed_public_envelopes_are_typed(media, odd):
    stream = PublicStream(media, video=None, odd=odd)
    with stream.client() as client:
        verdict = vod.check_source_url(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
    assert not verdict.ok and verdict.code in TYPED_ERRORS and verdict.reason
    for platform in ("twitch", "kick"):
        listing = listed(stream, platform)
        assert not listing.vods and not listing.highlights and not listing.clips
        assert listing.code in TYPED_ERRORS and listing.reason
    assert not stream.downloads


def save_slice(env, source, path, *, clip_id, local_start):
    from autoclip import db
    from autoclip.types import ClipRecord

    local = [{"start": local_start, "end": local_start + 20}]
    offset = clip.source_offset_s(env.conn, source.sha256)
    rec = ClipRecord(
        id=clip_id, campaign_id=source.campaign_id, path=str(path), source_sha256=source.sha256,
        duration_s=20, best_platform="instagram", score=82, phash="0000000000000000",
        originality=["context_card"],
        caption_text=f"RiverLab races through the canyon for attempt {clip_id}",
        segments=clip.shift_segments(local, offset),
    )
    db.save_clip(env.conn, rec)
    return rec, local


def test_TV7_two_stretches_share_timeline_for_evidence_and_posting(
    media, make_env, monkeypatch, tmp_path,
):
    from datetime import timedelta

    from autoclip import db, memberrules
    from autoclip.types import Source
    from conftest import iso
    from loopkit import pick_campaign
    from test_remote import NOW

    stream = PublicStream(media, clips=[
        twitch_clip("FirstRally", 900, 5000), twitch_clip("SecondRally", 1800, 4000),
    ])
    stream.install(monkeypatch)
    env = make_env()
    camp = make_campaign(source_footage_urls=[VIDEO], ends_at=iso(NOW + timedelta(days=3)))
    pick_campaign(env, camp, status="joined")
    memberrules.store(env.conn, camp.id, "Clip moments from the canyon rally.", NOW)
    sources = sorted(fetch.run(env.conn, env.cfg, camp.id),
                     key=lambda source: clip.source_offset_s(env.conn, source.sha256))
    assert len(sources) >= 2
    first, second = sources[:2]
    logical = f"twitch:vod:{VIDEO_ID}"
    assert first.sha256 != second.sha256
    assert {clip.logical_source_id(env.conn, src.sha256) for src in (first, second)} == {logical}
    offset = clip.source_offset_s(env.conn, second.sha256)
    first_offset = clip.source_offset_s(env.conn, first.sha256)
    assert offset > first_offset > 0

    # A later public signal can shift the downloaded window without changing VOD identity.
    replay = PublicStream(media[::-1], clips=[twitch_clip("ChangedRally", 960, 6000)])
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    replay_meta = {}
    replay_files = replay.download(replay_dir, meta_out=replay_meta)
    previous = fetch.source_meta(env.conn, first.sha256)
    changed = next(p for p in replay_files if
                   previous["vod_offset_s"] < replay_meta[p.resolve()]["vod_offset_s"]
                   < previous["vod_end_s"] - 30)
    overlap_offset = replay_meta[changed.resolve()]["vod_offset_s"]
    overlap_source = Source(campaign_id=camp.id, path=str(changed), sha256=fetch.sha256_file(changed))
    assert overlap_source.sha256 not in {first.sha256, second.sha256}
    db.save_source(env.conn, overlap_source)
    db.kv_set(env.conn, f"source_meta:{overlap_source.sha256}", json.dumps(replay_meta[changed.resolve()]))
    assert clip.logical_source_id(env.conn, overlap_source.sha256) == logical

    results = {}
    for name, source, start in (
        ("posted", first, overlap_offset - first_offset + 10.0),
        ("new-stretch", second, 10.0),
        ("overlap", overlap_source, 11.0),
    ):
        path = tmp_path / f"{name}.mp4"
        shutil.copyfile(media[0], path)
        results[name] = save_slice(env, source, path, clip_id=name, local_start=start)

    rec, local = results["new-stretch"]
    facts = clip.source_facts(env.conn, second.sha256)
    allowed_sources = clip.resolve_allowed_sources(env.conn, camp, second, cfg=env.cfg)
    evidence = clip.write_evidence(Path(rec.path), rec, second, {"slice_segments": local}, clip_context={
        "source_id": clip.logical_source_id(env.conn, second.sha256),
        "source_offset_s": offset, "source_facts": facts,
        "source_origin_url": allowed_sources["source_origin_url"],
    })
    payload = json.loads(evidence.read_text())
    assert rec.segments == [{"start": 10 + offset, "end": 30 + offset}]
    assert payload["source_id"] == logical and payload["source_offset_s"] == offset
    assert payload["slice_segments"] == local
    assert payload["source_origin_url"] == VIDEO
    assert payload["source_facts"]["stretch_start_s"] == offset
    assert payload["source_facts"]["channel"] == CHANNEL
    context = clip.format_clip_context_block([], allowed_sources)
    assert CHANNEL in context.lower() and "Canyon Rally" in context

    env.conn.execute("UPDATE clips SET created_at=?", (iso(NOW - timedelta(hours=2)),))
    env.conn.execute("UPDATE clips SET status='posted' WHERE id='posted'")
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, "
        "post_id, verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("posted", "ig1", "instagram", "posted-original", "published",
         "https://www.instagram.com/reel/TvTest/", "TvTest", 1, 1, iso(NOW - timedelta(days=2))),
    )
    env.conn.commit()
    account = next(a for a in env.cfg.accounts if a.id == "ig1")
    refused = {}
    candidates, stats = loop.scan_clips(
        env.conn, account, NOW, active_platforms={"instagram"}, mark=False, refused=refused,
    )
    ids = {item[1].id for item in candidates}
    assert "new-stretch" in ids, (ids, refused, stats)
    assert "overlap" not in ids and stats["duplicate"] == 1, (ids, refused, stats)


@seed(28107)
@PROPERTY
@given(st.integers(0, 50_000), st.integers(0, 40), st.integers(1, 30))
def test_TV7_property_slice_coordinates_preserve_duration(offset, start, length):
    original = [{"start": start, "end": start + length}]
    shifted = clip.shift_segments(original, offset)
    assert shifted == [{"start": start + offset, "end": start + length + offset}]
    assert original == [{"start": start, "end": start + length}]


def test_TV8_user_added_vod_is_never_fetched_by_other_campaign(
    media, make_env, monkeypatch, capsys,
):
    stream = PublicStream(media, clips=[twitch_clip("CampaignRally", 1500, 400)])
    stream.install(monkeypatch)
    env = make_env()
    for identifier in ("cr-owner", "cr-other"):
        env.seed.campaign(make_campaign(id=identifier, title="RiverLab Twitch canyon highlights",
                                        source_footage_urls=[]))
    _, added = call_cli(capsys, "source", "add", "cr-owner", VIDEO, "--json")
    assert added["ok"], added
    cfg = config.load()
    stream.events.clear()
    assert fetch.run(env.conn, cfg, "cr-other") == []
    assert stream.events == []
    assert fetch.run(env.conn, cfg, "cr-owner")
    assert stream.downloads
    assert not env.rows("SELECT sha256 FROM sources WHERE campaign_id='cr-other'")


@seed(28108)
@PROPERTY
@given(st.integers(10, 1_000_000))
def test_TV8_property_user_additions_do_not_leak(media, make_env, capsys, number):
    env = make_env(home_name=f"scope-{number}")
    try:
        owner, other = f"cr-{number}", f"cr-{number + 1}"
        for campaign in (owner, other):
            env.seed.campaign(make_campaign(id=campaign, source_footage_urls=[]))
        _, payload = call_cli(capsys, "source", "add", owner, str(media[0]), "--json")
        assert payload["ok"], payload
        cfg = config.load()
        assert fetch.run(env.conn, cfg, other) == []
        assert fetch.run(env.conn, cfg, owner)
        assert env.rows("SELECT DISTINCT campaign_id FROM sources") == [(owner,)]
    finally:
        env.conn.close()
        shutil.rmtree(env.home)


def test_TV8_channel_never_authorizes_a_foreign_channel(media, make_env, monkeypatch):
    channel_url = f"{TWITCH}/{CHANNEL}"
    stream = PublicStream(media, archives=[twitch_video(884, owner="unrelated")])
    stream.install(monkeypatch)
    env = make_env()
    camp = make_campaign(source_footage_urls=[channel_url])
    env.seed.campaign(camp)
    assert fetch.run(env.conn, env.cfg, camp.id) == []
    assert not stream.downloads
    assert not any(event[:2] == ("http", "metadata") for event in stream.events), stream.events


def test_TV9_cli_add_list_remove(media, make_env, monkeypatch, capsys):
    stream = PublicStream(media)
    stream.install(monkeypatch)
    env = make_env()
    campaign = "cr-1"
    env.seed.campaign(make_campaign(id=campaign, source_footage_urls=[]))
    assert call_cli(capsys, "source", "check", VIDEO, "--json")[1]["ok"]
    assert call_cli(capsys, "source", "add", campaign, VIDEO, "--json")[1]["ok"]
    _, listing = call_cli(capsys, "source", "list", campaign, "--json")
    assert VIDEO in json.dumps(listing)
    assert call_cli(capsys, "source", "remove", campaign, VIDEO, "--json")[1]["ok"]
    _, listing = call_cli(capsys, "source", "list", campaign, "--json")
    assert VIDEO not in json.dumps(listing)


def test_TV9_bridge_checks_adds_refuses_and_removes(media, make_env, monkeypatch, capsys):
    stream = PublicStream(media)
    stream.install(monkeypatch)
    env = make_env()
    campaign = "cr-1"
    env.seed.campaign(make_campaign(id=campaign, source_footage_urls=[]))
    code, checked = call_cli(capsys, "app", "source-check", "--url", VIDEO)
    assert code == 0 and checked["ok"], checked
    code, added = call_cli(capsys, "app", "source-add", "--campaign-id", campaign, "--url", VIDEO)
    assert code == 0 and added["ok"], added
    before = {p.name: p.read_bytes() for p in env.home.glob("*.yaml")}
    assert any(VIDEO.encode() in contents for contents in before.values())

    refused = f"{TWITCH}/videos/99999"
    code, result = call_cli(capsys, "app", "source-add", "--campaign-id", campaign, "--url", refused)
    assert code == 0 and not result["ok"] and result["code"] == "deleted_or_expired", result
    assert {p.name: p.read_bytes() for p in env.home.glob("*.yaml")} == before

    code, removed = call_cli(capsys, "app", "source-remove", "--campaign-id", campaign, "--url", VIDEO)
    assert code == 0 and removed["ok"], removed
    assert all(VIDEO not in path.read_text() for path in env.home.glob("*.yaml"))


@seed(28109)
@PROPERTY
@given(st.integers(200_000, 999_999))
def test_TV9_property_refused_urls_never_persist(media, make_env, monkeypatch, capsys, number):
    stream = PublicStream(media)
    stream.install(monkeypatch)
    env = make_env(home_name=f"refused-{number}")
    try:
        env.seed.campaign(make_campaign(source_footage_urls=[]))
        url = f"{TWITCH}/videos/{number}"
        before = {p.name: p.read_bytes() for p in env.home.glob("*.yaml")}
        _, result = call_cli(capsys, "source", "add", "cr-1", url, "--json")
        assert not result["ok"] and "deleted" in json.dumps(result).lower(), result
        assert {p.name: p.read_bytes() for p in env.home.glob("*.yaml")} == before
    finally:
        env.conn.close()
        shutil.rmtree(env.home)


def http_events(stream):
    return [event for event in stream.events if event[0] == "http"]


def test_TV10_public_call_budgets_and_pacing(media):
    stream = PublicStream(media, clips=[twitch_clip(f"Moment{i}", 300 + i * 900, 3000)
                                        for i in range(50)])
    with stream.client() as client:
        meta = vod.inspect_vod(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
        vod.gather_signals(meta, client=client, sleep=stream.sleep, max_chat_probes=500)
    calls = http_events(stream)
    assert 1 <= sum(event[1] == "chat" for event in calls) <= 24
    assert len(calls) <= 30
    signal_calls = calls[1:]  # The explicit inspect and gather calls have separate budgets.
    assert all(b[2] - a[2] >= 0.245 for a, b in zip(signal_calls, signal_calls[1:])), calls
    stream.events.clear()
    listed(stream, "kick")
    calls = http_events(stream)
    assert 1 <= len(calls) <= 5
    by_host = {}
    for _, _, elapsed, url in calls:
        previous = by_host.get(httpx.URL(url).host)
        if previous is not None:
            assert elapsed - previous >= 0.245, calls
        by_host[httpx.URL(url).host] = elapsed


@seed(28110)
@PROPERTY
@given(st.sampled_from([403, 429]), st.sampled_from(["metadata", "clips", "chat"]))
def test_TV10_property_public_refusals_stop_immediately(media, tmp_path, code, stage):
    stream = PublicStream(media, refusal=(stage, code))
    folder = tmp_path / f"refusal-{stage}-{code}"
    folder.mkdir(exist_ok=True)
    try:
        try:
            stream.download(folder)
        except vod.VodUnavailable as error:
            assert error.code == "rate_limited" and error.reason, (error, stream.events)
        else:
            pytest.fail(f"download continued after {code} on {stage}: {stream.events}")
        calls = http_events(stream)
        assert [event[1] for event in calls].count(stage) == 1
        assert calls[-1][1] == stage
        assert not stream.downloads
    finally:
        shutil.rmtree(folder)


@pytest.mark.parametrize("invalid", ["silent", "too-short"])
def test_TV4_probe_rejects_invalid_downloaded_media(media, tmp_path, invalid):
    broken = tmp_path / "invalid.mp4"
    args = ["-an"] if invalid == "silent" else ["-t", "3"]
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), *args, "-c", "copy", str(broken)],
                   check=True)
    stream = PublicStream((broken, media[1], media[2]), clips=[
        twitch_clip("FirstMoment", 900, 1000), twitch_clip("SecondMoment", 3000, 900),
    ])
    output = tmp_path / "downloaded"
    output.mkdir()
    files = stream.download(output)
    assert files
    invalid_path = stream.downloads[0][3]
    assert invalid_path not in files and not invalid_path.exists()


def test_TV1_hostile_source_add_never_persists(make_env, capsys):
    env = make_env()
    env.seed.campaign(make_campaign(source_footage_urls=[]))
    for url in ("https://twitch.tv.riverlab.example/videos/104729",
                "https://kick.com@riverlab.example/riverlab", "javascript:alert(1)"):
        _, verdict = call_cli(capsys, "source", "add", "cr-1", url, "--json")
        assert not verdict["ok"], (url, verdict)
    config_text = "\n".join(path.read_text() for path in env.home.glob("*.yaml"))
    assert "riverlab.example" not in config_text
    assert "javascript:" not in config_text


@pytest.mark.parametrize("status", [403, 429])
def test_TV10_kick_refusal_stops_before_next_public_read(media, status):
    stream = PublicStream(media, refusal=("archives", status))
    listing = listed(stream, "kick")
    assert listing.code == "rate_limited" and listing.reason
    assert [event[1] for event in http_events(stream)] == ["channel", "archives"]


@pytest.mark.parametrize(("url", "video_id", "duration"), [
    (f"{KICK}/{CHANNEL}/videos/{UUID}", UUID, DURATION),
    (f"{KICK}/{CHANNEL}/clips/clip_CanyonFinal", "clip_CanyonFinal", 50),
    ("https://clips.twitch.tv/CanyonFinal", "CanyonFinal", 50),
])
def test_TV3_platform_urls_reach_the_download_and_storage_path(
    media, make_env, monkeypatch, url, video_id, duration,
):
    stream = PublicStream(media, other_media={url: (video_id, duration)})
    stream.install(monkeypatch)
    env = make_env()
    camp = make_campaign(source_footage_urls=[url])
    env.seed.campaign(camp)
    downloaded = fetch.run(env.conn, env.cfg, camp.id)
    assert downloaded and stream.downloads, stream.events
    assert len(downloaded) == len(env.rows("SELECT sha256 FROM sources"))
    assert all(Path(source.path).is_file() for source in downloaded)
    if duration > 600:
        bounded(ranges_of(stream), duration)
        assert {fetch.source_meta(env.conn, source.sha256)["vod_source_id"]
                for source in downloaded} == {f"kick:vod:{video_id}"}
    else:
        assert len(downloaded) == 1


UNAVAILABLE_AVAILABILITIES = ("subscriber_only", "private", "needs_auth", "premium_only")
UNAVAILABLE_STATUSES = ("RECORDING", "PRIVATE", "SUBSCRIBER_ONLY", "LIVE")
MUSIC_CHAPTERS = ("Music", "DJ", "Listening Party", "Starting Soon", "BRB", "Ending Soon")
CHAT_MUSIC_CUES = ("dmca", "copyright", "muted", "!song", "what song")


def test_TV2_unavailable_signals_independently_rejected(media):
    # Twitch: vary availability, status, and live flag independently on archives, highlights, and clips.
    tw_archives = [
        twitch_video(101, day=10, status="RECORDED", availability="public", isLive=False),
        twitch_video(102, day=28, status="RECORDED", availability="subscriber_only", isLive=False),
        twitch_video(103, day=27, status="RECORDED", availability="private", isLive=False),
        twitch_video(104, day=26, status="RECORDED", availability="needs_auth", isLive=False),
        twitch_video(105, day=25, status="RECORDED", availability="premium_only", isLive=False),
        twitch_video(106, day=24, status="RECORDING", availability="public", isLive=False),
        twitch_video(107, day=23, status="PRIVATE", availability="public", isLive=False),
        twitch_video(108, day=22, status="SUBSCRIBER_ONLY", availability="public", isLive=False),
        twitch_video(109, day=21, status="LIVE", availability="public", isLive=False),
        twitch_video(110, day=20, status="RECORDED", availability="public", isLive=True),
    ]
    tw_highlights = [
        twitch_video(201, day=10, status="RECORDED", availability="public", isLive=False),
        twitch_video(202, day=28, status="RECORDED", availability="needs_auth", isLive=False),
        twitch_video(203, day=27, status="PRIVATE", availability="public", isLive=False),
        twitch_video(204, day=26, status="RECORDED", availability="public", isLive=True),
    ]
    tw_clips = [
        twitch_clip("ValidClip", 300, 50, day=10, broadcaster=CHANNEL,
                    status="RECORDED", availability="public", isLive=False),
        twitch_clip("SubClip", 400, 9000, day=28, broadcaster=CHANNEL,
                    status="RECORDED", availability="subscriber_only", isLive=False),
        twitch_clip("PrivClip", 500, 8900, day=27, broadcaster=CHANNEL,
                    status="RECORDED", availability="private", isLive=False),
        twitch_clip("AuthClip", 600, 8800, day=26, broadcaster=CHANNEL,
                    status="RECORDED", availability="needs_auth", isLive=False),
        twitch_clip("PremClip", 700, 8700, day=25, broadcaster=CHANNEL,
                    status="RECORDED", availability="premium_only", isLive=False),
        twitch_clip("RecClip", 800, 8600, day=24, broadcaster=CHANNEL,
                    status="RECORDING", availability="public", isLive=False),
        twitch_clip("PrivStatusClip", 900, 8500, day=23, broadcaster=CHANNEL,
                    status="PRIVATE", availability="public", isLive=False),
        twitch_clip("SubStatusClip", 1000, 8400, day=22, broadcaster=CHANNEL,
                    status="SUBSCRIBER_ONLY", availability="public", isLive=False),
        twitch_clip("LiveStatusClip", 1100, 8300, day=21, broadcaster=CHANNEL,
                    status="LIVE", availability="public", isLive=False),
        twitch_clip("LiveFlagClip", 1200, 8200, day=20, broadcaster=CHANNEL,
                    status="RECORDED", availability="public", isLive=True),
    ]
    tw_listing = listed(
        PublicStream(media, archives=tw_archives, highlights=tw_highlights, clips=tw_clips),
        "twitch", max_vods=10, max_highlights=10, max_clips=10,
    )
    assert [item.item_id for item in tw_listing.vods] == ["101"]
    assert [item.item_id for item in tw_listing.highlights] == ["201"]
    assert [item.item_id for item in tw_listing.clips] == ["ValidClip"]

    # Kick: vary availability, status, and live flag independently on VODs and clips.
    good_uuid = "11111111-1111-4111-8111-111111111111"
    kk_vods = [
        kick_video(good_uuid, day=10, status="RECORDED", availability="public", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222221", day=28, status="RECORDED",
                   availability="subscriber_only", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222222", day=27, status="RECORDED",
                   availability="private", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222223", day=26, status="RECORDED",
                   availability="needs_auth", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222224", day=25, status="RECORDED",
                   availability="premium_only", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222225", day=24, status="RECORDING",
                   availability="public", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222226", day=23, status="PRIVATE",
                   availability="public", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222227", day=22, status="SUBSCRIBER_ONLY",
                   availability="public", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222228", day=21, status="LIVE",
                   availability="public", is_live=False),
        kick_video("22222222-2222-4222-8222-222222222229", day=20, status="RECORDED",
                   availability="public", is_live=True),
    ]
    kk_clips = [
        kick_clip("clip_Valid", day=10, views=50, status="RECORDED", availability="public", is_live=False),
        kick_clip("clip_Sub", day=28, views=9000, status="RECORDED", availability="subscriber_only", is_live=False),
        kick_clip("clip_Priv", day=27, views=8900, status="RECORDED", availability="private", is_live=False),
        kick_clip("clip_Auth", day=26, views=8800, status="RECORDED", availability="needs_auth", is_live=False),
        kick_clip("clip_Prem", day=25, views=8700, status="RECORDED", availability="premium_only", is_live=False),
        kick_clip("clip_Rec", day=24, views=8600, status="RECORDING", availability="public", is_live=False),
        kick_clip("clip_PrivStatus", day=23, views=8500, status="PRIVATE", availability="public", is_live=False),
        kick_clip("clip_SubStatus", day=22, views=8400, status="SUBSCRIBER_ONLY", availability="public", is_live=False),
        kick_clip("clip_LiveStatus", day=21, views=8300, status="LIVE", availability="public", is_live=False),
        kick_clip("clip_LiveFlag", day=20, views=8200, status="RECORDED", availability="public", is_live=True),
    ]
    kk_listing = listed(
        PublicStream(media, kick_items=kk_vods, kick_clips=kk_clips),
        "kick", max_vods=10, max_clips=10,
    )
    assert [item.item_id for item in kk_listing.vods] == [good_uuid]
    assert [item.item_id for item in kk_listing.clips] == ["clip_Valid"]


@seed(28201)
@settings(max_examples=24, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.sampled_from(["twitch", "kick"]),
    st.sampled_from(["vod", "clip"]),
    st.sampled_from(["availability", "status", "live"]),
    st.sampled_from(UNAVAILABLE_AVAILABILITIES),
    st.sampled_from(UNAVAILABLE_STATUSES),
    st.integers(1, 14),
    st.integers(15, 28),
    st.integers(500, 100_000),
)
def test_TV2_property_independent_unavailability_signals_never_chosen(
    media, platform, kind, signal_kind, availability, status, good_day, bad_day, bad_views,
):
    bad_fields = {"status": "RECORDED", "availability": "public"}
    if platform == "twitch":
        bad_fields["isLive"] = False
    else:
        bad_fields["is_live"] = False

    if signal_kind == "availability":
        bad_fields["availability"] = availability
    elif signal_kind == "status":
        bad_fields["status"] = status
    else:
        bad_fields["isLive" if platform == "twitch" else "is_live"] = True

    if platform == "twitch":
        if kind == "vod":
            stream = PublicStream(media, archives=[
                twitch_video(501, day=good_day, status="RECORDED", availability="public", isLive=False),
                twitch_video(999, day=bad_day, **bad_fields),
            ])
            listing = listed(stream, "twitch", max_vods=1)
            assert [item.item_id for item in listing.vods] == ["501"]
        else:
            stream = PublicStream(media, clips=[
                twitch_clip("GoodClip", 300, 10, day=good_day, broadcaster=CHANNEL,
                            status="RECORDED", availability="public", isLive=False),
                twitch_clip("BadClip", 600, bad_views, day=bad_day, broadcaster=CHANNEL, **bad_fields),
            ])
            listing = listed(stream, "twitch", max_clips=1)
            assert [item.item_id for item in listing.clips] == ["GoodClip"]
    else:
        good_uuid = "11111111-1111-4111-8111-111111111111"
        bad_uuid = "99999999-9999-4999-8999-999999999999"
        if kind == "vod":
            stream = PublicStream(media, kick_items=[
                kick_video(good_uuid, day=good_day, views=10, status="RECORDED",
                           availability="public", is_live=False),
                kick_video(bad_uuid, day=bad_day, views=bad_views, **bad_fields),
            ])
            listing = listed(stream, "kick", max_vods=1)
            assert [item.item_id for item in listing.vods] == [good_uuid]
        else:
            stream = PublicStream(media, kick_clips=[
                kick_clip("clip_Good", day=good_day, views=10, status="RECORDED",
                          availability="public", is_live=False),
                kick_clip("clip_Bad", day=bad_day, views=bad_views, **bad_fields),
            ])
            listing = listed(stream, "kick", max_clips=1)
            assert [item.item_id for item in listing.clips] == ["clip_Good"]


@pytest.mark.parametrize("platform", ["twitch", "kick"])
def test_TV2_foreign_channel_items_excluded_on_twitch_and_kick(media, platform):
    foreigners = [
        ("canyon_reposts", 50_000_000, 28),
        ("hosted_friend", 12_000_000, 27),
        ("collab_partner", 8_000_000, 26),
        (f"{CHANNEL}_clips", 99_000_000, 28),
    ]
    if platform == "twitch":
        archives = [
            twitch_video(301, day=5, owner=CHANNEL, viewCount=20),
            twitch_video(302, day=6, owner="RiverLab", viewCount=25),
        ] + [
            twitch_video(400 + i, day=day, owner=owner, viewCount=views)
            for i, (owner, views, day) in enumerate(foreigners)
        ]
        highlights = [
            twitch_video(311, day=5, owner=CHANNEL, viewCount=20),
        ] + [
            twitch_video(450 + i, day=day, owner=owner, viewCount=views)
            for i, (owner, views, day) in enumerate(foreigners)
        ]
        clips = [
            twitch_clip("OwnClip", 300, 20, day=5, broadcaster=CHANNEL),
        ] + [
            twitch_clip(f"ForeignClip{i}", 600 + i * 60, views, day=day, broadcaster=owner)
            for i, (owner, views, day) in enumerate(foreigners)
        ]
        listing = listed(
            PublicStream(media, archives=archives, highlights=highlights, clips=clips),
            "twitch", max_vods=5, max_highlights=5, max_clips=5,
        )
        assert [item.item_id for item in listing.vods] == ["302", "301"]
        assert [item.item_id for item in listing.highlights] == ["311"]
        assert [item.item_id for item in listing.clips] == ["OwnClip"]
        assert all(item.channel == CHANNEL for item in (*listing.vods, *listing.highlights, *listing.clips))
    else:
        own_uuid = "11111111-1111-4111-8111-111111111111"
        own_case_uuid = "11111111-1111-4111-8111-111111111112"
        vods = [
            kick_video(own_uuid, day=5, owner=CHANNEL, views=20),
            kick_video(own_case_uuid, day=6, owner="RiverLab", views=25),
        ] + [
            kick_video(f"99999999-9999-4999-8999-99999999990{i}", day=day, owner=owner, views=views)
            for i, (owner, views, day) in enumerate(foreigners)
        ]
        clips = [
            kick_clip("clip_Own", day=5, owner=CHANNEL, views=20),
        ] + [
            kick_clip(f"clip_Foreign{i}", day=day, owner=owner, views=views)
            for i, (owner, views, day) in enumerate(foreigners)
        ]
        listing = listed(
            PublicStream(media, kick_items=vods, kick_clips=clips),
            "kick", max_vods=5, max_clips=5,
        )
        assert [item.item_id for item in listing.vods] == [own_case_uuid, own_uuid]
        assert [item.item_id for item in listing.clips] == ["clip_Own"]
        assert all(item.channel == CHANNEL for item in (*listing.vods, *listing.clips))


@seed(28202)
@settings(max_examples=20, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.sampled_from(["twitch", "kick"]),
    st.sampled_from(["repost", "hosted", "collab"]),
    st.one_of(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=3, max_size=12)
        .filter(lambda s: s.lower() != CHANNEL),
        st.sampled_from([f"{CHANNEL}2", f"{CHANNEL}_live", f"the_{CHANNEL}"]),
    ),
    st.integers(1, 100_000_000),
    st.integers(0, 500),
)
def test_TV2_property_foreign_channel_never_listed(
    media, platform, relation, foreign_channel, foreign_views, own_views,
):
    if platform == "twitch":
        stream = PublicStream(
            media,
            archives=[
                twitch_video(701, day=10, owner=CHANNEL, viewCount=own_views),
                twitch_video(702, day=28, owner=foreign_channel, viewCount=foreign_views,
                             title=f"{relation} stream"),
            ],
            clips=[
                twitch_clip("OwnMoment", 300, own_views, day=10, broadcaster=CHANNEL),
                twitch_clip("ForeignMoment", 900, foreign_views, day=28,
                            broadcaster=foreign_channel, title=f"{relation} clip"),
            ],
        )
        listing = listed(stream, "twitch", max_vods=5, max_clips=5)
        assert [item.item_id for item in listing.vods] == ["701"]
        assert [item.item_id for item in listing.clips] == ["OwnMoment"]
    else:
        own_uuid = "11111111-1111-4111-8111-111111111111"
        foreign_uuid = "88888888-8888-4888-8888-888888888888"
        stream = PublicStream(
            media,
            kick_items=[
                kick_video(own_uuid, day=10, owner=CHANNEL, views=own_views),
                kick_video(foreign_uuid, day=28, owner=foreign_channel, views=foreign_views,
                           session_title=f"{relation} stream"),
            ],
            kick_clips=[
                kick_clip("clip_Own", day=10, owner=CHANNEL, views=own_views),
                kick_clip("clip_Foreign", day=28, owner=foreign_channel, views=foreign_views,
                          title=f"{relation} clip"),
            ],
        )
        listing = listed(stream, "kick", max_vods=5, max_clips=5)
        assert [item.item_id for item in listing.vods] == [own_uuid]
        assert [item.item_id for item in listing.clips] == ["clip_Own"]
    assert all(item.channel == CHANNEL for item in (*listing.vods, *listing.highlights, *listing.clips))


def _tv5_state(
    *, clean, flagged, cue, clean_views=500, flagged_views=500,
    clean_msgs=45, flagged_msgs=45, clean_bursts=20, flagged_bursts=20,
    chapter_name="Listening Party", chat_cue="dmca",
):
    clean_probes = (
        [vod.ChatProbe(clean, 15, clean_msgs, clean_bursts, 0, ("PogChamp",))]
        if clean_msgs > 0 else []
    )
    flagged_probes = (
        [vod.ChatProbe(flagged + offset, 15, flagged_msgs if offset == 0 else 1,
                       flagged_bursts if offset == 0 else 0,
                       10 if cue == "chat" else 0,
                       (chat_cue, "what song") if cue == "chat" else ("PogChamp",))
         for offset in ((-60, -30, 0, 30, 60) if cue == "chat" else (0,))]
        if flagged_msgs > 0 else []
    )
    clips = []
    if clean_views > 0:
        clips.append(vod.ViewerClip("CleanRally", clean, 22, clean_views))
    if flagged_views > 0:
        clips.append(vod.ViewerClip("FlaggedRally", flagged, 22, flagged_views))
    chapters = [vod.Chapter(flagged - 300, flagged + 300, chapter_name)] if cue == "chapter" else []
    muted = [(flagged - 90, flagged - 60), (flagged + 60, flagged + 90)] if cue == "near_mute" else []
    return signals(duration=4200, chat=clean_probes + flagged_probes, clips=clips,
                   chapters=chapters, muted=muted)


@pytest.mark.parametrize("cue,cap", [("chapter", 0.25), ("chat", 0.45), ("near_mute", 0.35)])
@pytest.mark.parametrize("clean_first", [True, False])
def test_TV5_equally_lively_clean_wins_first_or_last(cue, cap, clean_first):
    clean, flagged = (900, 2400) if clean_first else (2400, 900)
    state = _tv5_state(clean=clean, flagged=flagged, cue=cue)
    winner = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert winner.start <= clean < winner.end, (cue, clean_first, winner)
    assert not (winner.start <= flagged < winner.end), (cue, clean_first, winner)

    # Check multiplicative penalty bound against the exact same flagged stretch with music_ok=True.
    two_penalized = vod.select_stretches(state, music_ok=False, max_stretches=2)
    s_clean = next(s for s in two_penalized if s.start <= clean < s.end)
    s_flagged_penalized = next(s for s in two_penalized if s.start <= flagged < s.end)
    assert s_clean.score > s_flagged_penalized.score > 0
    two_music_ok = vod.select_stretches(state, music_ok=True, max_stretches=2)
    s_flagged_unpenalized = next(s for s in two_music_ok if s.start <= flagged < s.end)
    assert s_flagged_penalized.score <= s_flagged_unpenalized.score * cap + 1e-3, (
        cue, clean_first, s_flagged_penalized.score, s_flagged_unpenalized.score, cap,
    )


@pytest.mark.parametrize("cue", ["chapter", "chat", "near_mute"])
@pytest.mark.parametrize("clean_first", [True, False])
def test_TV5_clearly_livelier_stretch_vs_flagged_follows_rule(cue, clean_first):
    clean, flagged = (900, 2400) if clean_first else (2400, 900)

    # 1. Clearly livelier clean stretch beats flagged stretch under music_ok=False.
    clean_stronger = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=5000, flagged_views=200, clean_msgs=90, flagged_msgs=20,
        clean_bursts=40, flagged_bursts=5,
    )
    first = vod.select_stretches(clean_stronger, music_ok=False, max_stretches=1)[0]
    assert first.start <= clean < first.end, (cue, clean_first, first)

    # 2. Under music_ok=True (music campaign, MV1), no music penalty applies:
    #    a clearly livelier flagged stretch wins whether first or last.
    flagged_stronger = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=100, flagged_views=5000, clean_msgs=15, flagged_msgs=90,
        clean_bursts=2, flagged_bursts=40,
    )
    first_music_ok = vod.select_stretches(flagged_stronger, music_ok=True, max_stretches=1)[0]
    assert first_music_ok.start <= flagged < first_music_ok.end, (cue, clean_first, first_music_ok)

    # 3. Under music_ok=False, penalty is multiplicative in (0, 1] (not hard-excluded):
    #    an overwhelmingly livelier unmuted flagged stretch still outranks a nearly dead clean stretch.
    flagged_overwhelming = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=0, flagged_views=50_000, clean_msgs=1, flagged_msgs=200,
        clean_bursts=0, flagged_bursts=100,
    )
    first_overwhelming = vod.select_stretches(flagged_overwhelming, music_ok=False, max_stretches=1)[0]
    assert first_overwhelming.start <= flagged < first_overwhelming.end, (
        cue, clean_first, first_overwhelming,
    )

    # 4. Under music_ok=False, a modestly livelier flagged stretch (smaller than the rule penalty)
    #    still loses to the clean stretch, proving the penalty is not a negligible tie-breaker.
    flagged_slightly_stronger = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=500, flagged_views=650, clean_msgs=45, flagged_msgs=55,
        clean_bursts=20, flagged_bursts=24,
    )
    first_slight = vod.select_stretches(flagged_slightly_stronger, music_ok=False, max_stretches=1)[0]
    assert first_slight.start <= clean < first_slight.end, (cue, clean_first, first_slight)


@seed(28203)
@settings(max_examples=24, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(600, 1200).map(lambda t: t // 30 * 30),
    st.integers(2100, 3000).map(lambda t: t // 30 * 30),
    st.booleans(),
    st.sampled_from(["chapter", "chat", "near_mute"]),
    st.sampled_from(MUSIC_CHAPTERS),
    st.sampled_from(CHAT_MUSIC_CUES),
    st.integers(100, 5000),
)
def test_TV5_property_position_and_liveliness_follow_rule(
    t1, t2, clean_first, cue, chapter_name, chat_cue, views,
):
    clean, flagged = (t1, t2) if clean_first else (t2, t1)

    # Equally lively: clean wins regardless of sitting first or last.
    equal = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=views, flagged_views=views,
        chapter_name=chapter_name, chat_cue=chat_cue,
    )
    top_eq = vod.select_stretches(equal, music_ok=False, max_stretches=1)[0]
    assert top_eq.start <= clean < top_eq.end, (clean, flagged, cue, chapter_name, chat_cue, top_eq)

    # Clearly livelier clean: clean always wins regardless of position.
    livelier_clean = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=views * 5, flagged_views=views,
        clean_msgs=90, flagged_msgs=20, clean_bursts=40, flagged_bursts=5,
        chapter_name=chapter_name, chat_cue=chat_cue,
    )
    top_clean = vod.select_stretches(livelier_clean, music_ok=False, max_stretches=1)[0]
    assert top_clean.start <= clean < top_clean.end

    # Clearly livelier flagged: under music_ok=True (unpenalized), flagged wins regardless of position.
    livelier_flagged = _tv5_state(
        clean=clean, flagged=flagged, cue=cue,
        clean_views=views, flagged_views=views * 5,
        clean_msgs=20, flagged_msgs=90, clean_bursts=5, flagged_bursts=40,
        chapter_name=chapter_name, chat_cue=chat_cue,
    )
    top_flagged = vod.select_stretches(livelier_flagged, music_ok=True, max_stretches=1)[0]
    assert top_flagged.start <= flagged < top_flagged.end


def test_TV4_channel_download_shares_total_byte_budget_across_videos(media, tmp_path):
    vids = {
        "204729": twitch_video("204729", day=28, lengthSeconds=240),
        "204730": twitch_video("204730", day=27, lengthSeconds=240),
        "204731": twitch_video("204731", day=26, lengthSeconds=240),
    }
    other_media = {f"{TWITCH}/videos/{vid}": (vid, 240) for vid in vids}
    stream = PublicStream(
        media,
        video=None,
        videos=vids,
        archives=list(vids.values()),
        other_media=other_media,
        predicted_size=450_000_000,
        downloaded_sizes=(450_000_000, 450_000_000, 450_000_000),
    )
    with stream.client() as client:
        files = vod.download_url(
            f"{TWITCH}/{CHANNEL}",
            tmp_path,
            max_items=3,
            max_total_bytes=1_000_000_000,
            client=client,
            ydl_factory=stream.ydl,
            sleep=stream.sleep,
        )
    assert len(files) == 2, files
    assert len(stream.downloads) == 2
    assert sum(path.stat().st_size for path in files) == 900_000_000
    assert sum(path.stat().st_size for path in files) <= 1_000_000_000


def test_TV7_clip_run_shifts_vod_slice_segments_and_records_evidence(
    media, make_env, monkeypatch, tmp_path,
):
    from autoclip import db

    stream = PublicStream(media, clips=[twitch_clip("OffsetMoment", 1800, 5000)])
    stream.install(monkeypatch)
    env = make_env()
    camp = make_campaign(source_footage_urls=[VIDEO])
    env.seed.campaign(camp)
    sources = fetch.run(env.conn, env.cfg, camp.id)
    assert sources
    source = sources[0]
    offset = clip.source_offset_s(env.conn, source.sha256)
    assert offset > 0.0
    local_segs = [{"start": 12.5, "end": 37.5}]

    def fake_run_pipeline(_cfg, src, _options_file):
        job_dir = tmp_path / f"job_{src.sha256[:8]}"
        job_dir.mkdir(parents=True, exist_ok=True)
        out_mp4 = job_dir / "clip_0.mp4"
        shutil.copyfile(media[0], out_mp4)
        render_doc = {"outputs": [{
            "clip": 0,
            "path": str(out_mp4),
            "duration": 25.0,
            "score": 88.0,
            "best_platform": "instagram",
            "originality": ["context_card"],
            "caption_preset": "hormozi",
            "card_style": "minimal",
            "phash": "00000000000000ab",
            "hook_archetype": "curiosity",
            "segments": list(local_segs),
            "captions_burned": True,
            "cap_dialogue_count": 6,
            "qc": {"ok": True},
        }]}
        score_doc = {"clips": [{
            "clip": 0,
            "summary": "RiverLab lands the canyon jump on the final lap.",
            "hook": "Watch the last-second canyon jump.",
            "title": "RiverLab final canyon jump",
            "mode": "speech",
        }]}
        (job_dir / "render.json").write_text(json.dumps(render_doc), encoding="utf-8")
        (job_dir / "score.json").write_text(json.dumps(score_doc), encoding="utf-8")
        return job_dir, {"job_id": "tv7-offset-job"}

    monkeypatch.setattr(clip, "_run_pipeline", fake_run_pipeline)
    ready = clip.run(env.conn, env.cfg, source, camp)
    assert len(ready) == 1
    rec = ready[0]
    expected_segs = [{"start": 12.5 + offset, "end": 37.5 + offset}]
    assert rec.segments == expected_segs, (rec.segments, expected_segs, offset)

    row = env.conn.execute("SELECT json FROM clips WHERE id=?", (rec.id,)).fetchone()
    assert row is not None
    stored = json.loads(row["json"])
    assert stored["segments"] == expected_segs

    logical = f"twitch:vod:{VIDEO_ID}"
    expected_cid = clip._clip_id(source, {"segments": expected_segs}, source_id=logical)
    assert rec.id == expected_cid

    evidence_path = Path(rec.path).with_suffix(".evidence.json")
    assert evidence_path.is_file(), evidence_path
    ev = json.loads(evidence_path.read_text())
    assert ev["source_id"] == logical
    assert ev["source_offset_s"] == offset
    assert ev["slice_segments"] == local_segs
    assert ev["source_origin_url"] == VIDEO
    assert ev["source_facts"]["stretch_start_s"] == offset
    assert ev["source_facts"]["channel"] == CHANNEL


RULE_SHORT_VOD_MAX_S = 600.0
RULE_MIN_STRETCH_S = 45.0
RULE_MAX_STRETCH_S = 300.0
RULE_MAX_STRETCHES_PER_VOD = 3
RULE_MAX_VOD_TOTAL_S = 720.0
RULE_MIN_STRETCH_GAP_S = 60.0
RULE_MAX_STRETCH_BYTES = 600_000_000
RULE_MAX_VOD_TOTAL_BYTES = 1_500_000_000
RULE_POLITE_DELAY_S = 0.25
RULE_MAX_CHANNEL_REQUESTS = 5
RULE_MAX_CHAT_PROBES = 24
RULE_MAX_GQL_REQUESTS_PER_VOD = 30


def _assert_tv3_all_pairs_and_bounds(stretches, duration, muted=()):
    assert len(stretches) <= RULE_MAX_STRETCHES_PER_VOD, (len(stretches), stretches)
    total = sum(s.end - s.start for s in stretches)
    assert total <= RULE_MAX_VOD_TOTAL_S + 1e-6, (total, stretches)
    for s in stretches:
        length = s.end - s.start
        assert 0.0 <= s.start < s.end <= duration + 1e-6, (s, duration)
        assert RULE_MIN_STRETCH_S - 1e-6 <= length <= RULE_MAX_STRETCH_S + 1e-6, (s, length)
        for m_s, m_e in muted:
            assert max(s.start, m_s) >= min(s.end, m_e) - 1e-6, (s, (m_s, m_e))
    # Check EVERY pair of chosen stretches, not just neighbours in pick order.
    for i in range(len(stretches)):
        for j in range(i + 1, len(stretches)):
            a, b = (
                (stretches[i], stretches[j])
                if stretches[i].start <= stretches[j].start
                else (stretches[j], stretches[i])
            )
            assert a.end <= b.start + 1e-6, ("overlap", i, j, a, b, stretches)
            assert a.end + RULE_MIN_STRETCH_GAP_S <= b.start + 1e-6, (
                "gap_violation", i, j, a, b, b.start - a.end, stretches,
            )


def test_TV3_pairwise_gap_and_bounds_with_close_first_and_third_peaks():
    # Peak 1 (best) at 900s, peak 2 (second best) far away at 2400s,
    # peak 3 (third best) right beside peak 1 at 1080s / 1170s (within overlap or gap of peak 1),
    # peak 4 (fourth best) at 3150s well separated.
    muted = [(1710.0, 1890.0)]
    state = signals(
        duration=3600,
        clips=[
            vod.ViewerClip("BestPeak", 900.0, 25.0, 80_000),
            vod.ViewerClip("FarSecondPeak", 2400.0, 25.0, 40_000),
            vod.ViewerClip("CloseThirdPeakA", 1080.0, 25.0, 35_000),
            vod.ViewerClip("CloseThirdPeakB", 1170.0, 25.0, 30_000),
            vod.ViewerClip("CleanFourthPeak", 3150.0, 25.0, 8_000),
        ],
        chat=[
            vod.ChatProbe(900.0, 15.0, 120, 60, 0, ("PogChamp",)),
            vod.ChatProbe(2400.0, 15.0, 90, 45, 0, ("LUL",)),
            vod.ChatProbe(1080.0, 15.0, 85, 42, 0, ("PogChamp",)),
            vod.ChatProbe(1170.0, 15.0, 80, 40, 0, ("PogChamp",)),
            vod.ChatProbe(3150.0, 15.0, 40, 15, 0, ("LUL",)),
        ],
        muted=muted,
    )
    stretches = vod.select_stretches(state, music_ok=False)
    assert len(stretches) >= 2
    _assert_tv3_all_pairs_and_bounds(stretches, 3600.0, muted)
    assert any(s.start <= 900.0 < s.end for s in stretches), stretches
    assert any(s.start <= 2400.0 < s.end for s in stretches), stretches
    # With max-width 300s stretches across 3 well-separated peaks, total length must still stay <= 720s.
    wide = vod.select_stretches(state, music_ok=False, window_s=300.0)
    assert len(wide) == 3, wide
    _assert_tv3_all_pairs_and_bounds(wide, 3600.0, muted)


@seed(28301)
@settings(max_examples=35, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(900, 14_400),
    st.integers(0, 100),
    st.integers(0, 100),
    st.integers(-290, 290),
    st.lists(
        st.tuples(st.integers(30, 14_300), st.integers(50, 20_000), st.integers(10, 60)),
        min_size=1, max_size=5,
    ),
    st.lists(
        st.tuples(st.integers(60, 14_000), st.integers(30, 240)),
        min_size=0, max_size=2,
    ),
)
def test_TV3_property_all_pairs_gap_and_bounds_with_clustered_peaks(
    duration, p1_pct, p2_pct, delta3, extras, raw_muted,
):
    # Peak 1 (best) in first third, peak 2 (2nd best) far away in second half,
    # peak 3 (3rd best) right beside peak 1 so non-adjacent pair checks are exercised.
    p1 = max(60, min(duration - 600, int(60 + (duration // 3 - 60) * (p1_pct / 100.0))))
    p2_lo = min(duration - 90, p1 + 540)
    p2_hi = max(p2_lo, duration - 90)
    p2 = int(p2_lo + (p2_hi - p2_lo) * (p2_pct / 100.0))
    p3 = max(30, min(duration - 30, p1 + delta3))

    clips = [
        vod.ViewerClip("P1", float(p1), 24.0, 90_000),
        vod.ViewerClip("P2", float(p2), 24.0, 45_000),
        vod.ViewerClip("P3", float(p3), 24.0, 38_000),
    ]
    chat = [
        vod.ChatProbe(float(p1), 15.0, 110, 55, 0, ("PogChamp",)),
        vod.ChatProbe(float(p2), 15.0, 80, 40, 0, ("LUL",)),
        vod.ChatProbe(float(p3), 15.0, 75, 36, 0, ("PogChamp",)),
    ]
    for idx, (raw_t, views, dur) in enumerate(extras):
        t = float(max(15, min(duration - 15, raw_t % duration)))
        clips.append(vod.ViewerClip(f"E{idx}", t, float(dur), views))
        chat.append(vod.ChatProbe(t, 15.0, 30 + (views % 50), 10 + (views % 20), 0, ("LUL",)))

    muted = []
    for raw_s, mlen in raw_muted:
        ms = float(raw_s % max(61, duration - 60))
        me = float(min(duration, ms + mlen))
        if me > ms:
            muted.append((ms, me))

    state = signals(duration=duration, clips=clips, chat=chat, muted=muted)
    stretches = vod.select_stretches(state, music_ok=False)
    _assert_tv3_all_pairs_and_bounds(stretches, float(duration), muted)
    wide = vod.select_stretches(state, music_ok=False, window_s=300.0)
    _assert_tv3_all_pairs_and_bounds(wide, float(duration), muted)


def _multi_stretch_channel_stream(
    media,
    *,
    vod1_sizes,
    vod2_pred,
    vod2_size,
    vod3_pred=250_000_000,
    vod3_size=250_000_000,
):
    # Each VOD is 7200s (> SHORT_VOD_MAX_S) with well-separated peaks so one VOD yields multiple stretch files.
    vids = {
        "301001": twitch_video("301001", day=28, lengthSeconds=7200),
        "301002": twitch_video("301002", day=27, lengthSeconds=7200),
        "301003": twitch_video("301003", day=26, lengthSeconds=7200),
    }
    peak_offsets = (900, 2700, 4800)[: len(vod1_sizes)]
    all_clips = [
        twitch_clip(f"V1P{i}", off, 5000 - i * 100, day=28, video_id="301001")
        for i, off in enumerate(peak_offsets)
    ] + [
        twitch_clip("V2P0", 900, 5000, day=27, video_id="301002"),
        twitch_clip("V2P1", 3000, 4500, day=27, video_id="301002"),
        twitch_clip("V3P0", 900, 5000, day=26, video_id="301003"),
    ]
    other_media = {f"{TWITCH}/videos/{vid}": (vid, 7200) for vid in vids}
    pred_by_url = {
        f"{TWITCH}/videos/301001": min(vod1_sizes),
        f"{TWITCH}/videos/301002": vod2_pred,
        f"{TWITCH}/videos/301003": vod3_pred,
    }
    return PublicStream(
        media,
        video=None,
        videos=vids,
        archives=list(vids.values()),
        clips=all_clips,
        other_media=other_media,
        predicted_sizes_by_url=pred_by_url,
        downloaded_sizes=(*vod1_sizes, vod2_size, vod2_size, vod3_size),
    )


def test_TV4_channel_budget_across_multi_stretch_recordings(media, tmp_path):
    # VOD 1 produces 2 stretch files (300 MB + 250 MB = 550 MB total).
    # Remaining budget handed to VOD 2 is exactly 500 MB (1050 MB - 550 MB).
    # Case A: VOD 2 predicted stretch is exactly 500 MB -> starts and completes (1 file),
    # leaving 0 bytes so VOD 2's 2nd stretch and VOD 3 never start.
    dir_fit = tmp_path / "fit"
    stream_fit = _multi_stretch_channel_stream(
        media,
        vod1_sizes=(300_000_000, 250_000_000),
        vod2_pred=500_000_000,
        vod2_size=500_000_000,
        vod3_pred=100_000_000,
        vod3_size=100_000_000,
    )
    with stream_fit.client() as client:
        files_fit = vod.download_url(
            f"{TWITCH}/{CHANNEL}", dir_fit, max_items=3, max_total_bytes=1_050_000_000,
            client=client, ydl_factory=stream_fit.ydl, sleep=stream_fit.sleep,
        )
    assert len(files_fit) == 3, files_fit
    assert stream_fit.download_urls == [
        f"{TWITCH}/videos/301001", f"{TWITCH}/videos/301001", f"{TWITCH}/videos/301002",
    ]
    assert sum(p.stat().st_size for p in files_fit) == 1_050_000_000

    # Case B: Same 550 MB used by VOD 1 across 2 files, remaining budget is 500 MB,
    # but VOD 2 predicted stretch is 501 MB -> VOD 2 must NOT start any download,
    # and VOD 3 (also > 500 MB) must NOT start either.
    dir_over = tmp_path / "over"
    stream_over = _multi_stretch_channel_stream(
        media,
        vod1_sizes=(300_000_000, 250_000_000),
        vod2_pred=501_000_000,
        vod2_size=501_000_000,
        vod3_pred=501_000_000,
        vod3_size=501_000_000,
    )
    with stream_over.client() as client:
        files_over = vod.download_url(
            f"{TWITCH}/{CHANNEL}", dir_over, max_items=3, max_total_bytes=1_050_000_000,
            client=client, ydl_factory=stream_over.ydl, sleep=stream_over.sleep,
        )
    assert len(files_over) == 2, files_over
    assert stream_over.download_urls == [
        f"{TWITCH}/videos/301001", f"{TWITCH}/videos/301001",
    ]
    assert sum(p.stat().st_size for p in files_over) == 550_000_000


@seed(28302)
@settings(max_examples=14, deadline=None, database=None,
          phases=NO_SHRINK_PHASES,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.lists(st.integers(120_000_000, 220_000_000), min_size=2, max_size=3),
    st.integers(150_000_000, 260_000_000),
    st.integers(-20_000_000, 20_000_000),
)
def test_TV4_property_channel_shared_budget_multi_file_recordings(
    media, tmp_path, vod1_sizes, vod2_size, margin,
):
    vod1_total = sum(vod1_sizes)
    budget = vod1_total + vod2_size + margin
    assert budget >= vod1_total
    folder = tmp_path / f"chb-{vod1_total}-{vod2_size}-{margin}"
    folder.mkdir(exist_ok=True)
    stream = _multi_stretch_channel_stream(
        media,
        vod1_sizes=tuple(vod1_sizes),
        vod2_pred=vod2_size,
        vod2_size=vod2_size,
        vod3_pred=vod2_size + 50_000_000,
        vod3_size=vod2_size + 50_000_000,
    )
    try:
        with stream.client() as client:
            files = vod.download_url(
                f"{TWITCH}/{CHANNEL}", folder, max_items=3, max_total_bytes=budget,
                client=client, ydl_factory=stream.ydl, sleep=stream.sleep,
            )
        spent = sum(p.stat().st_size for p in files)
        assert spent <= budget, (spent, budget)
        vod1_dls = [u for u in stream.download_urls if u.endswith("/301001")]
        vod2_dls = [u for u in stream.download_urls if u.endswith("/301002")]
        vod3_dls = [u for u in stream.download_urls if u.endswith("/301003")]
        assert len(vod1_dls) == len(vod1_sizes), (vod1_sizes, stream.download_urls)
        remaining_after_v1 = budget - vod1_total
        if remaining_after_v1 >= vod2_size:
            assert len(vod2_dls) == 1, (remaining_after_v1, vod2_size, stream.download_urls)
            assert spent == vod1_total + vod2_size
        else:
            assert len(vod2_dls) == 0, (remaining_after_v1, vod2_size, stream.download_urls)
            assert spent == vod1_total
        assert len(vod3_dls) == 0
    finally:
        shutil.rmtree(folder)


def _assert_hints_inside_stretch(stretch):
    length = stretch.end - stretch.start
    for hint in stretch.moment_hints:
        s_t = float(hint["start_s"])
        e_t = float(hint["end_s"])
        assert 0.0 <= s_t <= e_t <= length + 1e-6, (stretch, length, hint)


def test_TV7_moment_hints_stay_inside_stretch_and_relative(media, tmp_path):
    # Discover the stretch window around a peak at 1200s, then add a viewer clip
    # and a chat peak that start just before stretch.end and run past stretch.end.
    base = signals(
        duration=3600,
        clips=[vod.ViewerClip("CenterClip", 1200.0, 25.0, 8000)],
        chat=[vod.ChatProbe(1200.0, 15.0, 80, 40, 0, ("PogChamp",))],
    )
    anchor_stretch = vod.select_stretches(base, music_ok=False, max_stretches=1)[0]
    tail_clip_start = anchor_stretch.end - 5.0
    tail_chat_start = anchor_stretch.end - 3.0

    state = signals(
        duration=3600,
        clips=[
            vod.ViewerClip("CenterClip", 1200.0, 25.0, 8000),
            vod.ViewerClip("TailOverflowClip", tail_clip_start, 45.0, 3000),
        ],
        chat=[
            vod.ChatProbe(1200.0, 15.0, 80, 40, 0, ("PogChamp",)),
            vod.ChatProbe(tail_chat_start, 30.0, 95, 50, 0, ("LUL",)),
        ],
    )
    stretches = vod.select_stretches(state, music_ok=False, max_stretches=1)
    assert len(stretches) == 1
    s = stretches[0]
    length = s.end - s.start
    assert s.start <= tail_clip_start < s.end
    assert s.start <= tail_chat_start < s.end
    assert s.moment_hints
    _assert_hints_inside_stretch(s)
    reasons = [h["reason"] for h in s.moment_hints]
    assert any("8000_views" in r for r in reasons), s.moment_hints
    assert any("3000_views" in r for r in reasons), s.moment_hints
    assert any("95msgs" in r for r in reasons), s.moment_hints
    center_hint = next(h for h in s.moment_hints if "8000_views" in h["reason"])
    assert abs(center_hint["start_s"] - (1200.0 - s.start)) <= 0.2
    tail_clip_hint = next(h for h in s.moment_hints if "3000_views" in h["reason"])
    assert abs(tail_clip_hint["start_s"] - (tail_clip_start - s.start)) <= 0.2
    assert tail_clip_hint["end_s"] <= length + 1e-6

    # End-to-end check through download_url meta_out["moment_hints"].
    stream = PublicStream(
        media,
        clips=[
            twitch_clip("CenterClip", 1200, 8000, durationSeconds=25),
            twitch_clip("TailOverflowClip", int(tail_clip_start), 3000, durationSeconds=45),
        ],
    )
    meta = {}
    files = stream.download(tmp_path, meta_out=meta)
    assert files
    for path in files:
        info = meta[path.resolve()]
        stretch_len = float(info["vod_end_s"]) - float(info["vod_offset_s"])
        for h in info["moment_hints"]:
            assert 0.0 <= float(h["start_s"]) <= float(h["end_s"]) <= stretch_len + 1e-6, (info, h)


@seed(28303)
@settings(max_examples=30, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(1800, 10_800),
    st.integers(450, 9000),
    st.floats(min_value=1.0, max_value=20.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=25.0, max_value=90.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=25.0, max_value=60.0, allow_nan=False, allow_infinity=False),
)
def test_TV7_property_moment_hints_bounded_and_relative_to_stretch(
    duration, raw_anchor, tail_lead, clip_dur, chat_win,
):
    anchor = float(max(360, min(duration - 360, raw_anchor % max(361, duration - 360))))
    base_state = signals(
        duration=duration,
        clips=[vod.ViewerClip("AnchorClip", anchor, 25.0, 10_000)],
        chat=[vod.ChatProbe(anchor, 15.0, 70, 35, 0, ("PogChamp",))],
    )
    first = vod.select_stretches(base_state, music_ok=False, max_stretches=1)[0]
    tail_t = max(first.start + 1.0, first.end - tail_lead)
    head_t = max(0.0, first.start - 10.0)

    state = signals(
        duration=duration,
        clips=[
            vod.ViewerClip("AnchorClip", anchor, 25.0, 10_000),
            vod.ViewerClip("TailClip", tail_t, clip_dur, 4_000),
            vod.ViewerClip("HeadClip", head_t, 30.0, 2_000),
        ],
        chat=[
            vod.ChatProbe(anchor, 15.0, 70, 35, 0, ("PogChamp",)),
            vod.ChatProbe(tail_t, chat_win, 90, 45, 0, ("LUL",)),
        ],
    )
    stretches = vod.select_stretches(state, music_ok=False)
    assert stretches
    for stretch in stretches:
        length = stretch.end - stretch.start
        _assert_hints_inside_stretch(stretch)
        if stretch.start > length:
            for hint in stretch.moment_hints:
                assert float(hint["end_s"]) <= length + 1e-6 < stretch.start


# --- Additional TV1-TV10 numeric and ordering property tests (Item 4 audit) ---


@seed(28304)
@settings(max_examples=30, deadline=None, database=None)
@given(
    st.sampled_from(["http", "https"]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_", min_size=3, max_size=14)
    .filter(lambda s: s[0].isalnum() and s.lower() not in {
        "directory", "settings", "login", "signup", "search", "categories", "browse", "api",
        "videos", "video", "clip", "clips", "about", "home", "schedule", "downloads", "jobs",
        "p", "terms", "privacy", "dmca", "support", "help", "following", "subscriptions",
        "inventory", "wallet", "drops", "turbo", "prime", "moderator", "popout", "embed",
        "u", "team", "collections", "transactions", "dashboard", "community", "store",
    }),
    st.integers(10_000, 9_999_999_999),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=6, max_size=24)
    .filter(lambda s: s[0].isalnum()),
    st.uuids(),
)
def test_TV1_property_valid_urls_canonicalize_and_roundtrip(scheme, channel, digits, slug, uid):
    ch_low = channel.lower()
    uid_upper = str(uid).upper()
    uid_low = str(uid).lower()
    cases = [
        (f"{scheme}://twitch.tv/{channel}/video/{digits}?t=10s", "twitch", "vod", str(digits),
         f"https://www.twitch.tv/videos/{digits}", "video"),
        (f"{scheme}://www.twitch.tv/{channel}/clip/{slug}", "twitch", "clip", slug,
         f"https://clips.twitch.tv/{slug}", "video"),
        (f"{scheme}://m.twitch.tv/{channel}/videos/", "twitch", "channel", "",
         f"https://www.twitch.tv/{ch_low}", "channel"),
        (f"{scheme}://kick.com/{channel}/videos/{uid_upper}", "kick", "vod", uid_low,
         f"https://kick.com/{ch_low}/videos/{uid_low}", "video"),
        (f"{scheme}://www.kick.com/{channel}?clip={slug}", "kick", "clip", slug,
         f"https://kick.com/{ch_low}/clips/{slug}", "video"),
        (f"{scheme}://kick.com/{channel}/clips", "kick", "channel", "",
         f"https://kick.com/{ch_low}", "channel"),
    ]
    for url, plat, kind, item_id, canonical, allowed_kind in cases:
        ref = vod.parse_url(url)
        assert ref is not None, url
        assert (ref.platform, ref.kind, ref.video_id, ref.canonical_url) == (plat, kind, item_id, canonical)
        again = vod.parse_url(ref.canonical_url)
        assert again is not None
        assert (again.platform, again.kind, again.video_id, again.canonical_url) == (
            ref.platform, ref.kind, ref.video_id, ref.canonical_url,
        )
        cls = allowed.classify(ref.canonical_url)
        assert cls is not None and cls.kind == allowed_kind, (ref.canonical_url, cls)


@seed(28305)
@settings(max_examples=20, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.lists(st.integers(1, 28), min_size=1, max_size=7, unique=True),
    st.lists(st.tuples(st.integers(0, 5), st.integers(1, 28)), min_size=1, max_size=8, unique=True),
    st.integers(1, 4),
    st.integers(1, 4),
)
def test_TV2_property_clips_highlights_and_kick_order_and_caps(
    media, highlight_days, clip_pairs, max_hl, max_cl,
):
    tw_stream = PublicStream(
        media,
        highlights=[twitch_video(500 + d, day=d) for d in highlight_days],
        clips=[
            twitch_clip(f"Clip_{i}_{v}_{d}", 300 + i * 60, v * 100, day=d, broadcaster=CHANNEL)
            for i, (v, d) in enumerate(clip_pairs)
        ],
    )
    tw_listing = listed(tw_stream, "twitch", max_highlights=max_hl, max_clips=max_cl)
    assert len(tw_listing.highlights) <= max_hl
    assert [it.published_at for it in tw_listing.highlights] == sorted(
        (it.published_at for it in tw_listing.highlights), reverse=True,
    )
    assert [it.item_id for it in tw_listing.highlights] == [
        str(500 + d) for d in sorted(highlight_days, reverse=True)[:max_hl]
    ]
    assert len(tw_listing.clips) <= max_cl
    tw_clip_keys = [(it.view_count, it.published_at) for it in tw_listing.clips]
    assert tw_clip_keys == sorted(tw_clip_keys, reverse=True)
    expected_top = sorted(
        ((v * 100, f"2026-11-{d:02d}T14:00:00Z") for v, d in clip_pairs),
        reverse=True,
    )[:max_cl]
    assert tw_clip_keys == expected_top

    kk_stream = PublicStream(
        media,
        kick_items=[
            kick_video(f"11111111-1111-4111-8111-1111111111{d:02d}", day=d)
            for d in highlight_days
        ],
        kick_clips=[
            kick_clip(f"kclip_{i}_{v}_{d}", day=d, views=v * 100)
            for i, (v, d) in enumerate(clip_pairs)
        ],
    )
    kk_listing = listed(kk_stream, "kick", max_vods=max_hl, max_clips=max_cl)
    assert len(kk_listing.vods) <= max_hl
    assert [it.published_at for it in kk_listing.vods] == sorted(
        (it.published_at for it in kk_listing.vods), reverse=True,
    )
    assert len(kk_listing.clips) <= max_cl
    kk_clip_keys = [(it.view_count, it.published_at) for it in kk_listing.clips]
    assert kk_clip_keys == sorted(kk_clip_keys, reverse=True)
    assert kk_clip_keys == expected_top


def test_TV3_monotonicity_highest_signal_bin_wins():
    state = signals(
        duration=4800,
        clips=[
            vod.ViewerClip("SmallPeak", 900.0, 20.0, 100),
            vod.ViewerClip("DominantPeak", 3300.0, 20.0, 50_000),
            vod.ViewerClip("MidPeak", 1800.0, 20.0, 1_000),
        ],
        chat=[
            vod.ChatProbe(900.0, 15.0, 10, 2, 0, ("nice",)),
            vod.ChatProbe(1800.0, 15.0, 25, 8, 0, ("LUL",)),
            vod.ChatProbe(3300.0, 15.0, 120, 60, 0, ("PogChamp",)),
        ],
    )
    stretches = vod.select_stretches(state, music_ok=False)
    assert [s.start for s in stretches] == sorted(s.start for s in stretches)
    top = max(stretches, key=lambda s: s.score)
    assert top.start <= 3300.0 < top.end, (top, stretches)
    only_one = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert only_one.start <= 3300.0 < only_one.end, only_one


@seed(28306)
@settings(max_examples=24, deadline=None, database=None)
@given(
    st.integers(1200, 10_800),
    st.integers(1, 99),
    st.integers(1, 99),
    st.integers(20, 500),
)
def test_TV3_property_monotonicity_highest_signal_bin_in_top_stretch(
    duration, hi_pct, lo_pct, base_views,
):
    hi_t = float(max(60, min(duration - 60, int(60 + (duration - 120) * (hi_pct / 100.0)))) // 30 * 30 + 15)
    lo_t = float(max(60, min(duration - 60, int(60 + (duration - 120) * (lo_pct / 100.0)))) // 30 * 30 + 15)
    if abs(hi_t - lo_t) < 420:
        lo_t = float(min(duration - 60, hi_t + 480) if hi_t + 480 <= duration - 60 else max(60, hi_t - 480))
    state = signals(
        duration=duration,
        clips=[
            vod.ViewerClip("Lower", lo_t, 20.0, base_views),
            vod.ViewerClip("Highest", hi_t, 20.0, base_views * 20),
        ],
        chat=[
            vod.ChatProbe(lo_t, 15.0, 15, 4, 0, ("LUL",)),
            vod.ChatProbe(hi_t, 15.0, 120, 60, 0, ("PogChamp",)),
        ],
    )
    stretches = vod.select_stretches(state, music_ok=False)
    assert stretches
    assert [s.start for s in stretches] == sorted(s.start for s in stretches)
    top = max(stretches, key=lambda s: s.score)
    assert top.start <= hi_t < top.end, (hi_t, lo_t, top, stretches)
    only_one = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert only_one.start <= hi_t < only_one.end, (hi_t, lo_t, only_one)


def test_TV3_short_vod_boundary_600s_vs_601s(media, tmp_path):
    short_dir = tmp_path / "d600"
    short_dir.mkdir()
    short_stream = PublicStream(
        media,
        video=twitch_video(lengthSeconds=600),
        clips=[twitch_clip("Peak", 300, 1000)],
    )
    assert short_stream.download(short_dir)
    assert short_stream.downloads
    assert all(requested == [] for _, requested, _, _ in short_stream.downloads), short_stream.downloads

    long_dir = tmp_path / "d601"
    long_dir.mkdir()
    long_stream = PublicStream(
        media,
        video=twitch_video(lengthSeconds=601),
        clips=[twitch_clip("Peak", 300, 1000)],
    )
    assert long_stream.download(long_dir)
    ranges = ranges_of(long_stream)
    assert ranges
    bounded(ranges, 601)


@seed(28307)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.sampled_from([120, 599, 600, 601, 900, 3600]))
def test_TV3_property_short_vs_long_vod_threshold(media, tmp_path, duration):
    folder = tmp_path / f"dur-{duration}"
    folder.mkdir(exist_ok=True)
    stream = PublicStream(
        media,
        video=twitch_video(lengthSeconds=duration),
        clips=[twitch_clip("Peak", min(300, duration // 2), 1000)],
    )
    try:
        files = stream.download(folder)
        assert files
        if duration <= RULE_SHORT_VOD_MAX_S:
            assert stream.downloads
            assert all(requested == [] for _, requested, _, _ in stream.downloads), stream.downloads
        else:
            ranges = ranges_of(stream)
            assert ranges, (duration, stream.events)
            bounded(ranges, duration)
    finally:
        shutil.rmtree(folder)


@seed(28308)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(1, 50_000_000), st.booleans())
def test_TV4_property_single_stretch_byte_cap_enforced(media, tmp_path, delta, oversize):
    actual_size = RULE_MAX_STRETCH_BYTES + delta if oversize else RULE_MAX_STRETCH_BYTES - delta
    folder = tmp_path / f"cap-{oversize}-{delta}"
    folder.mkdir(exist_ok=True)
    stream = PublicStream(
        media,
        clips=[twitch_clip("OnePeak", 1800, 5000)],
        predicted_size=200_000_000,
        downloaded_sizes=(actual_size, actual_size, actual_size),
    )
    try:
        try:
            files = stream.download(folder, max_total_bytes=RULE_MAX_VOD_TOTAL_BYTES)
        except vod.VodUnavailable:
            files = []
        if oversize:
            assert files == [], (actual_size, files)
            assert list(folder.glob("*.mp4")) == []
        else:
            assert files
            assert all(p.stat().st_size <= RULE_MAX_STRETCH_BYTES for p in files)
    finally:
        shutil.rmtree(folder)


def test_TV5_muted_buffer_90s_boundary():
    muted = [(1800.0, 1860.0)]
    near_t = 1905.0
    far_t = 2400.0
    state = signals(
        duration=3600,
        clips=[
            vod.ViewerClip("NearMute", near_t, 20.0, 1000),
            vod.ViewerClip("FarClean", far_t, 20.0, 1000),
        ],
        chat=[
            vod.ChatProbe(near_t, 15.0, 50, 20, 0, ("PogChamp",)),
            vod.ChatProbe(far_t, 15.0, 50, 20, 0, ("PogChamp",)),
        ],
        muted=muted,
    )
    penalized = vod.select_stretches(state, music_ok=False, max_stretches=2)
    unpenalized = vod.select_stretches(state, music_ok=True, max_stretches=2)
    top_pen = max(penalized, key=lambda s: s.score)
    assert top_pen.start <= far_t < top_pen.end, penalized
    only_one = vod.select_stretches(state, music_ok=False, max_stretches=1)[0]
    assert only_one.start <= far_t < only_one.end, only_one
    s_near_pen = next(s for s in penalized if s.start <= near_t < s.end)
    s_near_ok = next(s for s in unpenalized if s.start <= near_t < s.end)
    s_far_pen = next(s for s in penalized if s.start <= far_t < s.end)
    s_far_ok = next(s for s in unpenalized if s.start <= far_t < s.end)
    assert s_near_pen.score <= s_near_ok.score * 0.35 + 1e-3
    assert abs(s_far_pen.score - s_far_ok.score) <= 1e-3


@seed(28309)
@settings(max_examples=24, deadline=None, database=None)
@given(
    st.sampled_from([("chapter", 0.25), ("chat", 0.45), ("near_mute", 0.35)]),
    st.integers(600, 1200).map(lambda t: t // 30 * 30),
    st.integers(2100, 2700).map(lambda t: t // 30 * 30),
    st.integers(100, 4000),
)
def test_TV5_property_penalty_factor_caps_and_muted_buffer(cue_cap, t_clean, t_flag, views):
    cue, cap = cue_cap
    state = _tv5_state(
        clean=t_clean, flagged=t_flag, cue=cue,
        clean_views=views, flagged_views=views,
    )
    penalized = vod.select_stretches(state, music_ok=False, max_stretches=2)
    unpenalized = vod.select_stretches(state, music_ok=True, max_stretches=2)
    s_flag_pen = next(s for s in penalized if s.start <= t_flag < s.end)
    s_flag_ok = next(s for s in unpenalized if s.start <= t_flag < s.end)
    s_clean_pen = next(s for s in penalized if s.start <= t_clean < s.end)
    s_clean_ok = next(s for s in unpenalized if s.start <= t_clean < s.end)
    assert 0.0 < s_flag_pen.score <= s_flag_ok.score * cap + 1e-3, (cue, cap, s_flag_pen, s_flag_ok)
    assert abs(s_clean_pen.score - s_clean_ok.score) <= 1e-3
    assert s_clean_pen.score > s_flag_pen.score


@seed(28310)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(300, 2400),
    st.integers(30, 90),
    st.integers(15, 40),
    st.booleans(),
)
def test_TV7_property_same_vod_overlap_threshold_across_stretches(
    media, make_env, tmp_path, base_offset, gap_or_shift, clip_len, should_overlap,
):
    from datetime import timedelta

    from autoclip import db, memberrules
    from autoclip.types import ClipRecord, Source
    from conftest import iso
    from loopkit import pick_campaign
    from test_remote import NOW

    case_dir = tmp_path / f"ov-{base_offset}-{gap_or_shift}-{clip_len}-{int(should_overlap)}"
    case_dir.mkdir(exist_ok=True)
    env = make_env()
    try:
        camp = make_campaign(id="cr-tv7-prop", ends_at=iso(NOW + timedelta(days=3)))
        pick_campaign(env, camp, status="joined")
        memberrules.store(env.conn, camp.id, "Clip moments from the canyon rally.", NOW)
        logical = f"twitch:vod:{VIDEO_ID}"

        sha1 = f"a{base_offset:063d}"
        sha2 = f"b{base_offset:063d}"
        off1 = float(base_offset)
        off2 = float(base_offset + 5) if should_overlap else float(base_offset + clip_len + gap_or_shift + 60)

        src_objs = {}
        for sha, off in ((sha1, off1), (sha2, off2)):
            fp = case_dir / f"{sha[:12]}.mp4"
            shutil.copyfile(media[0], fp)
            src = Source(campaign_id=camp.id, path=str(fp), sha256=sha)
            db.save_source(env.conn, src)
            db.kv_set(env.conn, f"source_meta:{sha}", json.dumps({
                "vod_source_id": logical, "vod_offset_s": off, "vod_end_s": off + 240.0,
                "vod_duration_s": 54_000.0, "origin_url": VIDEO,
            }))
            src_objs[sha] = src

        segs1 = clip.shift_segments([{"start": 10.0, "end": 10.0 + clip_len}], off1)
        segs2 = clip.shift_segments([{"start": 5.0, "end": 5.0 + clip_len}], off2)
        ph = "0123456789abcdef"

        c1_path = case_dir / "c1.mp4"
        c2_path = case_dir / "c2.mp4"
        shutil.copyfile(media[0], c1_path)
        shutil.copyfile(media[0], c2_path)

        rec1 = ClipRecord(
            id="c1", source_sha256=sha1, campaign_id=camp.id,
            path=str(c1_path), duration_s=float(clip_len),
            score=85.0, best_platform="instagram", phash=ph, segments=segs1,
            caption_text="RiverLab lands the canyon jump #canyon",
            originality=["context_card"],
        )
        rec2 = ClipRecord(
            id="c2", source_sha256=sha2, campaign_id=camp.id,
            path=str(c2_path), duration_s=float(clip_len),
            score=85.0, best_platform="instagram", phash=ph, segments=segs2,
            caption_text="RiverLab clears the second canyon ridge at sunset",
            originality=["context_card"],
        )
        db.save_clip(env.conn, rec1)
        db.save_clip(env.conn, rec2)
        env.conn.execute("UPDATE clips SET created_at=?", (iso(NOW - timedelta(hours=2)),))
        env.conn.execute("UPDATE clips SET status='posted' WHERE id='c1'")
        env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, "
            "post_id, verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("c1", "ig1", "instagram", f"orig-{base_offset}-{int(should_overlap)}", "published",
             "https://www.instagram.com/reel/TvProp/", "TvProp", 1, 1, iso(NOW - timedelta(days=2))),
        )
        env.conn.commit()

        opts = clip.build_options(env.conn, env.cfg, camp, source=src_objs[sha2])
        assert ph not in opts.get("known_phashes", [])

        account = next(a for a in env.cfg.accounts if a.id == "ig1")
        refused = {}
        candidates, stats = loop.scan_clips(
            env.conn, account, NOW, active_platforms={"instagram"}, mark=False, refused=refused,
        )
        cand_ids = {item[1].id for item in candidates}
        if should_overlap:
            assert "c2" not in cand_ids and stats["duplicate"] == 1, (segs1, segs2, cand_ids, refused, stats)
        else:
            assert "c2" in cand_ids and stats["duplicate"] == 0, (segs1, segs2, cand_ids, refused, stats)
    finally:
        env.conn.close()
        for db_file in (env.cfg.db_path, Path(f"{env.cfg.db_path}-wal"), Path(f"{env.cfg.db_path}-shm")):
            db_file.unlink(missing_ok=True)
        shutil.rmtree(case_dir, ignore_errors=True)


class _AlwaysChat(dict):
    def get(self, key, default=None):
        return ["PogChamp"]


@seed(28311)
@settings(max_examples=14, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(3600, 86_400),
    st.integers(1, 200),
    st.integers(0, 40),
    st.sampled_from(["twitch", "kick"]),
)
def test_TV10_property_request_budgets_and_polite_pacing(
    media, duration, requested_probes, clip_count, platform,
):
    stream = PublicStream(
        media,
        video=twitch_video(lengthSeconds=duration),
        clips=[twitch_clip(f"M{i}", 30 + (i * 120) % max(60, duration - 60), 1000 + i)
               for i in range(clip_count)],
        chat=_AlwaysChat(),
    )
    with stream.client() as client:
        meta = vod.inspect_vod(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
        vod.gather_signals(meta, client=client, sleep=stream.sleep, max_chat_probes=requested_probes)
    calls = http_events(stream)
    chat_calls = sum(e[1] == "chat" for e in calls)
    assert chat_calls <= min(requested_probes, RULE_MAX_CHAT_PROBES), (chat_calls, requested_probes)
    assert len(calls) <= RULE_MAX_GQL_REQUESTS_PER_VOD + 1, len(calls)
    gather_calls = calls[1:]
    assert all(
        b[2] - a[2] >= RULE_POLITE_DELAY_S - 0.005
        for a, b in zip(gather_calls, gather_calls[1:])
    ), gather_calls

    stream.events.clear()
    listed(stream, platform)
    ch_calls = http_events(stream)
    assert 1 <= len(ch_calls) <= RULE_MAX_CHANNEL_REQUESTS, (platform, len(ch_calls))
    by_host = {}
    for _, _, elapsed, url in ch_calls:
        host = httpx.URL(url).host
        if host in by_host:
            assert elapsed - by_host[host] >= RULE_POLITE_DELAY_S - 0.005, (platform, ch_calls)
        by_host[host] = elapsed


def test_TV10_default_gather_signals_respects_hard_24_probe_cap(media):
    stream = PublicStream(
        media,
        video=twitch_video(lengthSeconds=54_000),
        clips=[twitch_clip(f"Moment{i}", 300 + i * 900, 3000) for i in range(50)],
        chat=_AlwaysChat(),
    )
    with stream.client() as client:
        meta = vod.inspect_vod(VIDEO, client=client, ydl_factory=stream.ydl, sleep=stream.sleep)
        vod.gather_signals(meta, client=client, sleep=stream.sleep)
    calls = http_events(stream)
    chat_calls = sum(e[1] == "chat" for e in calls)
    assert 1 <= chat_calls <= RULE_MAX_CHAT_PROBES, chat_calls
    assert len(calls) <= RULE_MAX_GQL_REQUESTS_PER_VOD + 1, len(calls)


PARTIAL_ERROR_SPECS = {
    "network": ("HTTP Error 503: Service Unavailable", "network"),
    "too_large": ("File is larger than max-filesize", "network"),
    "unavailable": ("This video is subscriber-only", "sub_only"),
    "deleted": ("HTTP Error 404: Not Found", "deleted_or_expired"),
    "rate_limited": ("HTTP Error 429: Too Many Requests", "rate_limited"),
}


def _three_peak_clips():
    return [
        twitch_clip("PeakOne", 900, 9000),
        twitch_clip("PeakTwo", 2400, 7000),
        twitch_clip("PeakThree", 4200, 5000),
    ]


@pytest.mark.parametrize("err_kind", ["network", "too_large", "unavailable", "deleted", "rate_limited"])
def test_TV4_partial_download_failure_counts_bytes_and_cleans_partial_files(media, tmp_path, err_kind):
    err_msg, expected_code = PARTIAL_ERROR_SPECS[err_kind]

    # Case 1: Budget 450 MB, partial 300 MB -> 150 MB left (< 200 MB init estimate and < 300 MB measured rate).
    # Stretch 2 must not start and the .part file must be removed.
    folder = tmp_path / f"part-block-{err_kind}"
    folder.mkdir()
    stream = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"error": err_msg, "partial_bytes": 300_000_000, "partial_suffix": ".part"},
            {"size": 200_000_000},
            {"size": 200_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_info:
        stream.download(folder, max_total_bytes=450_000_000)
    assert exc_info.value.code == expected_code, (err_kind, exc_info.value)
    assert len(stream.downloads) == 1, (err_kind, len(stream.downloads))
    assert list(folder.iterdir()) == [], list(folder.iterdir())

    # Case 2: Just below the 300 MB measured rate: budget 590 MB -> 290 MB left.
    # Initial 200 MB estimate would fit, but measured 300 MB rate exceeds 290 MB left -> stretch 2 must stop.
    folder_below = tmp_path / f"part-below-measured-{err_kind}"
    folder_below.mkdir()
    stream_below = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"error": err_msg, "partial_bytes": 300_000_000, "partial_suffix": ".part"},
            {"size": 200_000_000},
            {"size": 200_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_below:
        stream_below.download(folder_below, max_total_bytes=590_000_000)
    assert exc_below.value.code == expected_code, (err_kind, exc_below.value)
    assert len(stream_below.downloads) == 1, (err_kind, len(stream_below.downloads))
    assert list(folder_below.iterdir()) == [], list(folder_below.iterdir())

    # Case 3: Just above the 300 MB measured rate: budget 610 MB -> 310 MB left >= 300 MB measured rate.
    # Non-rate-limited errors allow stretch 2 (200 MB -> 110 MB left < 250 MB average measured rate -> stretch 3 stops).
    # Rate-limited still stops immediately after stretch 1.
    folder2 = tmp_path / f"part-fit-{err_kind}"
    folder2.mkdir()
    stream2 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"error": err_msg, "partial_bytes": 300_000_000, "partial_suffix": ".part"},
            {"size": 200_000_000},
            {"size": 200_000_000},
        ],
    )
    if err_kind == "rate_limited":
        with pytest.raises(vod.VodUnavailable) as exc2:
            stream2.download(folder2, max_total_bytes=610_000_000)
        assert exc2.value.code == "rate_limited"
        assert len(stream2.downloads) == 1
        assert list(folder2.iterdir()) == []
    else:
        files = stream2.download(folder2, max_total_bytes=610_000_000)
        assert len(files) == 1, (err_kind, files)
        assert len(stream2.downloads) == 2, (err_kind, len(stream2.downloads))
        assert sum(p.stat().st_size for p in files) == 200_000_000
        assert {p.resolve() for p in folder2.iterdir()} == {p.resolve() for p in files}


def test_TV4_deleted_after_check_files_count_toward_budget_and_rate(media, tmp_path):
    silent = tmp_path / "silent.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), "-an", "-c", "copy", str(silent)],
        check=True,
    )
    d1 = tmp_path / "del-silent"
    d1.mkdir()
    stream1 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"media_path": silent, "size": 300_000_000},
            {"size": 150_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable):
        stream1.download(d1, max_total_bytes=450_000_000)
    assert len(stream1.downloads) == 1, len(stream1.downloads)
    assert list(d1.iterdir()) == [], list(d1.iterdir())

    d2 = tmp_path / "del-oversize"
    d2.mkdir()
    stream2 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"size": 620_000_000},
            {"size": 100_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable):
        stream2.download(d2, max_total_bytes=750_000_000)
    assert len(stream2.downloads) == 1, len(stream2.downloads)
    assert list(d2.iterdir()) == [], list(d2.iterdir())


def test_TV4_measured_rate_above_and_below_initial_estimate(media, tmp_path):
    # Case A: Real rate ABOVE initial estimate blocks stretch 2.
    d_above = tmp_path / "rate-above"
    d_above.mkdir()
    s_above = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"size": 380_000_000},
            {"size": 380_000_000},
            {"size": 380_000_000},
        ],
    )
    files_above = s_above.download(d_above, max_total_bytes=650_000_000)
    assert len(files_above) == 1, files_above
    assert len(s_above.downloads) == 1, len(s_above.downloads)

    # Case B1: Real rate BELOW initial estimate (actual 120 MB vs estimate 300 MB).
    # Budget = 450 MB: stretch 1 deducts actual 120 MB (leaving 330 MB >= 300 MB estimate),
    # so stretch 2 starts and succeeds (total 240 MB, leaving 210 MB < 300 MB -> stretch 3 stops).
    d_below_fit = tmp_path / "rate-below-fit"
    d_below_fit.mkdir()
    s_below_fit = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=300_000_000,
        download_plan=[
            {"size": 120_000_000},
            {"size": 120_000_000},
            {"size": 120_000_000},
        ],
    )
    files_below_fit = s_below_fit.download(d_below_fit, max_total_bytes=450_000_000)
    assert len(files_below_fit) == 2, files_below_fit
    assert len(s_below_fit.downloads) == 2, len(s_below_fit.downloads)
    assert sum(p.stat().st_size for p in files_below_fit) == 240_000_000

    # Case B2: Same real rate below estimate, budget = 350 MB -> remaining after stretch 1 is 230 MB.
    # Conservative rate bound max(init_est, obs_bps) stays at 300 MB > 230 MB so stretch 2 does not start.
    d_below_guard = tmp_path / "rate-below-guard"
    d_below_guard.mkdir()
    s_below_guard = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=300_000_000,
        download_plan=[
            {"size": 120_000_000},
            {"size": 120_000_000},
            {"size": 120_000_000},
        ],
    )
    files_below_guard = s_below_guard.download(d_below_guard, max_total_bytes=350_000_000)
    assert len(files_below_guard) == 1, files_below_guard
    assert len(s_below_guard.downloads) == 1, len(s_below_guard.downloads)



def test_TV4_partial_download_failure_updates_measured_rate(media, tmp_path):
    # Failed partial download with high real rate (360 MB before network failure) must update measured rate
    # and count toward remaining budget (660 MB - 360 MB = 300 MB < 360 MB measured rate -> stretch 2 stops).
    d_part_rate = tmp_path / "rate-from-partial"
    d_part_rate.mkdir()
    s_part_rate = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=200_000_000,
        download_plan=[
            {"error": "HTTP Error 503: Service Unavailable", "partial_bytes": 360_000_000, "partial_suffix": ".part"},
            {"size": 360_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable):
        s_part_rate.download(d_part_rate, max_total_bytes=660_000_000)
    assert len(s_part_rate.downloads) == 1, len(s_part_rate.downloads)
    assert list(d_part_rate.iterdir()) == []


@seed(28401)
@settings(max_examples=20, deadline=None, database=None,
          phases=NO_SHRINK_PHASES,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["ok", "over_budget", "network", "too_large", "unavailable", "deleted", "reject_silent"]),
            st.integers(140_000_000, 360_000_000),
        ),
        min_size=3, max_size=3,
    ),
    st.integers(220_000_000, 820_000_000),
    st.integers(150_000_000, 220_000_000),
)
def test_TV4_property_partial_failures_and_rejected_files_budget_in_any_order(
    media, tmp_path, outcomes, budget, init_est,
):
    silent = tmp_path / "prop_silent.mp4"
    if not silent.exists():
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), "-an", "-c", "copy", str(silent)],
            check=True,
        )
    folder = tmp_path / f"ord-{budget}-{init_est}-{outcomes[0][0]}-{outcomes[1][0]}-{outcomes[2][0]}"
    folder.mkdir(exist_ok=True)
    # Resolve concrete byte sizes for each planned step (over_budget completes cleanly over remaining budget).
    plan = []
    resolved = []
    for kind, nbytes in outcomes:
        if kind == "ok":
            plan.append({"size": nbytes})
            resolved.append(("ok", nbytes))
        elif kind == "over_budget":
            # Complete download whose real size exceeds remaining budget (and stays <= 590 MB when budget allows).
            ob_bytes = min(590_000_000, max(nbytes, budget + 20_000_000))
            plan.append({"size": ob_bytes})
            resolved.append(("ok", ob_bytes))
        elif kind == "reject_silent":
            plan.append({"media_path": silent, "size": nbytes})
            resolved.append(("reject_silent", nbytes))
        else:
            err_msg, _ = PARTIAL_ERROR_SPECS[kind]
            plan.append({"error": err_msg, "partial_bytes": nbytes, "partial_suffix": ".part"})
            resolved.append((kind, nbytes))
    stream = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=init_est,
        download_plan=plan,
    )
    try:
        try:
            files = stream.download(folder, max_total_bytes=budget)
        except vod.VodUnavailable:
            files = []
        started = len(stream.downloads)
        prior_bytes = 0
        expected_ok = 0
        for i in range(started):
            rem = budget - prior_bytes
            assert rem > 0, (i, prior_bytes, budget, resolved)
            obs_avg = (prior_bytes / i) if i > 0 else 0.0
            rate_est = max(float(init_est), obs_avg)
            assert int(rate_est) <= rem, (
                "started stretch over remaining budget", i, rate_est, rem, prior_bytes, budget, resolved,
            )
            kind, nbytes = resolved[i]
            if kind == "ok" and nbytes <= min(rem, 600_000_000):
                expected_ok += 1
            prior_bytes += nbytes
        assert len(files) == expected_ok, (files, expected_ok, started, resolved, budget)
        # Folder on disk must equal returned files exactly (no leftover partial, rejected, or over-budget files).
        on_disk = {p.resolve() for p in folder.iterdir()}
        assert on_disk == {p.resolve() for p in files}, (on_disk, files, resolved, budget)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("music_ok", [False, True])
@pytest.mark.parametrize("position", ["start", "middle", "end"])
def test_TV3_short_vod_with_muted_parts_never_downloaded_whole(media, tmp_path, position, music_ok):
    dur = 480
    muted_node = {
        "start": {"offset": 0, "duration": 120},
        "middle": {"offset": 180, "duration": 120},
        "end": {"offset": 360, "duration": 120},
    }[position]
    m_start = float(muted_node["offset"])
    m_end = m_start + float(muted_node["duration"])

    v = twitch_video(lengthSeconds=dur)
    v["muteInfo"] = {"mutedSegmentConnection": {"nodes": [muted_node]}}
    folder = tmp_path / f"short-{position}-{music_ok}"
    folder.mkdir()
    stream = PublicStream(media, video=v)
    files = stream.download(folder, music_ok=music_ok)
    assert files
    ranges = ranges_of(stream)
    assert ranges, (position, music_ok, stream.downloads)
    bounded(ranges, dur, [(m_start, m_end)])

    v_clean = twitch_video(lengthSeconds=dur)
    folder_clean = tmp_path / f"short-clean-{position}-{music_ok}"
    folder_clean.mkdir()
    stream_clean = PublicStream(media, video=v_clean)
    files_clean = stream_clean.download(folder_clean, music_ok=music_ok)
    assert len(files_clean) == 1
    assert len(stream_clean.downloads) == 1
    assert stream_clean.downloads[0][1] == [], stream_clean.downloads


@seed(28402)
@settings(max_examples=18, deadline=None, database=None,
          phases=NO_SHRINK_PHASES,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(120, 600),
    st.sampled_from(["none", "start", "middle", "end"]),
    st.integers(20, 90),
    st.booleans(),
)
def test_TV3_property_short_vod_muted_vs_clean_download_mode(
    media, tmp_path, duration, position, mute_len, music_ok,
):
    mute_len = min(mute_len, duration - 60)
    v = twitch_video(lengthSeconds=duration)
    muted = []
    if position == "start":
        muted = [(0, mute_len)]
    elif position == "middle":
        ms = (duration - mute_len) // 2
        muted = [(ms, ms + mute_len)]
    elif position == "end":
        muted = [(duration - mute_len, duration)]
    if muted:
        v["muteInfo"] = {
            "mutedSegmentConnection": {
                "nodes": [{"offset": ms, "duration": me - ms} for ms, me in muted],
            },
        }
    folder = tmp_path / f"sm-{duration}-{position}-{mute_len}-{int(music_ok)}"
    folder.mkdir(exist_ok=True)
    stream = PublicStream(media, video=v)
    try:
        files = stream.download(folder, music_ok=music_ok)
        assert files
        if not muted:
            assert len(stream.downloads) == 1
            assert stream.downloads[0][1] == [], (duration, stream.downloads)
        else:
            ranges = ranges_of(stream)
            assert ranges, (duration, position, muted, music_ok, stream.downloads)
            bounded(ranges, duration, [(float(ms), float(me)) for ms, me in muted])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_TV4_TV6_errors_in_the_middle_clean_return_and_rate_limit_stop(media, tmp_path):
    # Stretch 1 succeeds, stretch 2 fails cleanly (0 partial bytes) with network error, stretch 3 succeeds.
    d_some = tmp_path / "clean-some"
    d_some.mkdir()
    s_some = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"error": "HTTP Error 503: Service Unavailable", "partial_bytes": 0},
            {"size": 150_000_000},
        ],
    )
    files_some = s_some.download(d_some, max_total_bytes=1_500_000_000)
    assert len(files_some) == 2
    assert len(s_some.downloads) == 3

    # Stretch 1 succeeds, stretch 2 hits HTTP 429 (0 partial bytes) -> hard stop, raises rate_limited.
    d_rl = tmp_path / "clean-rl"
    d_rl.mkdir()
    s_rl = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"error": "HTTP Error 429: Too Many Requests", "partial_bytes": 0},
            {"size": 150_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_rl:
        s_rl.download(d_rl, max_total_bytes=1_500_000_000)
    assert exc_rl.value.code == "rate_limited"
    assert len(s_rl.downloads) == 2


def test_TV4_TV6_errors_in_the_middle_caller_error_and_disk_cleanup(media, tmp_path):
    # 1. All 3 stretches succeed -> returns all 3 files, no exception, zero partial files.
    d_all = tmp_path / "all-ok"
    d_all.mkdir()
    s_all = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[{"size": 150_000_000}, {"size": 150_000_000}, {"size": 150_000_000}],
    )
    files_all = s_all.download(d_all, max_total_bytes=1_500_000_000)
    assert len(files_all) == 3
    assert {p.resolve() for p in d_all.iterdir()} == {p.resolve() for p in files_all}

    # 2. Some succeed, middle fails with non-rate-limit error -> returns the succeeding files,
    #    no exception, and partial file from middle failure is deleted.
    d_some = tmp_path / "some-ok"
    d_some.mkdir()
    s_some = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"error": "HTTP Error 503: Service Unavailable", "partial_bytes": 40_000_000, "partial_suffix": ".part"},
            {"size": 150_000_000},
        ],
    )
    files_some = s_some.download(d_some, max_total_bytes=1_500_000_000)
    assert len(files_some) == 2, files_some
    assert len(s_some.downloads) == 3
    assert {p.resolve() for p in d_some.iterdir()} == {p.resolve() for p in files_some}

    # 3. Stretch 1 succeeds, stretch 2 hits HTTP 429 rate limit -> hard stop (stretch 3 never starts),
    #    caller sees VodUnavailable(code="rate_limited"), and partial file from stretch 2 is deleted.
    d_rl = tmp_path / "mid-rl"
    d_rl.mkdir()
    s_rl = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"error": "HTTP Error 429: Too Many Requests", "partial_bytes": 25_000_000, "partial_suffix": ".part"},
            {"size": 150_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_rl:
        s_rl.download(d_rl, max_total_bytes=1_500_000_000)
    assert exc_rl.value.code == "rate_limited"
    assert len(s_rl.downloads) == 2, len(s_rl.downloads)
    assert list(d_rl.iterdir()) == [], list(d_rl.iterdir())

    # 4. None succeed (all 3 fail with typed errors) -> caller sees typed VodUnavailable
    #    and zero partial files remain on disk.
    d_none = tmp_path / "none-ok"
    d_none.mkdir()
    s_none = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"error": "HTTP Error 503: Service Unavailable", "partial_bytes": 20_000_000, "partial_suffix": ".part"},
            {"error": "HTTP Error 404: Not Found", "partial_bytes": 20_000_000, "partial_suffix": ".part"},
            {"error": "This video is subscriber-only", "partial_bytes": 20_000_000, "partial_suffix": ".part"},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_none:
        s_none.download(d_none, max_total_bytes=1_500_000_000)
    assert exc_none.value.code == "sub_only", exc_none.value
    assert exc_none.value.reason
    assert list(d_none.iterdir()) == [], list(d_none.iterdir())


@seed(28403)
@settings(max_examples=16, deadline=None, database=None,
          phases=NO_SHRINK_PHASES,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.lists(
        st.sampled_from(["ok", "network", "too_large", "unavailable", "deleted", "rate_limited"]),
        min_size=3, max_size=3,
    ),
    st.integers(5_000_000, 30_000_000),
)
def test_TV4_TV6_property_middle_error_semantics_and_zero_partial_files(
    media, tmp_path, sequence, partial_bytes,
):
    folder = tmp_path / f"mid-{'-'.join(sequence)}-{partial_bytes}"
    folder.mkdir(exist_ok=True)
    plan = []
    for item in sequence:
        if item == "ok":
            plan.append({"size": 100_000_000})
        else:
            err_msg, _ = PARTIAL_ERROR_SPECS[item]
            plan.append({"error": err_msg, "partial_bytes": partial_bytes, "partial_suffix": ".part"})
    stream = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=100_000_000,
        download_plan=plan,
    )
    try:
        has_rl = "rate_limited" in sequence
        first_rl = sequence.index("rate_limited") if has_rl else None
        ok_count = sequence.count("ok")

        if has_rl:
            with pytest.raises(vod.VodUnavailable) as exc_info:
                stream.download(folder, max_total_bytes=1_500_000_000)
            assert exc_info.value.code == "rate_limited"
            assert len(stream.downloads) == first_rl + 1, (sequence, len(stream.downloads))
            assert list(folder.iterdir()) == [], list(folder.iterdir())
        elif ok_count == 0:
            with pytest.raises(vod.VodUnavailable) as exc_info:
                stream.download(folder, max_total_bytes=1_500_000_000)
            expected_last_code = PARTIAL_ERROR_SPECS[sequence[-1]][1]
            assert exc_info.value.code == expected_last_code, (sequence, exc_info.value)
            assert exc_info.value.reason
            assert list(folder.iterdir()) == [], list(folder.iterdir())
        else:
            files = stream.download(folder, max_total_bytes=1_500_000_000)
            assert len(files) == ok_count, (sequence, files)
            assert len(stream.downloads) == 3
            assert {p.resolve() for p in folder.iterdir()} == {p.resolve() for p in files}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_TV4_over_total_budget_stretch_and_short_vod_failed_probe_are_unlinked(media, tmp_path):
    # M06: Stretch actual size (300 MB <= 600 MB MAX_STRETCH_BYTES) pushes used_bytes over max_total_bytes (250 MB).
    # The over-budget stretch MUST be unlinked and not returned.
    d_over = tmp_path / "vod-over-total"
    d_over.mkdir()
    s_over = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[{"size": 300_000_000}, {"size": 100_000_000}],
    )
    with pytest.raises(vod.VodUnavailable):
        s_over.download(d_over, max_total_bytes=250_000_000)
    assert len(s_over.downloads) == 1
    assert s_over.downloads[0][2]["max_filesize"] == 250_000_000
    assert list(d_over.iterdir()) == [], list(d_over.iterdir())

    # M08: Short whole VOD (<= 600s, unmuted) that fails ffprobe (no audio stream) MUST be unlinked.
    silent = tmp_path / "short_silent.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), "-an", "-c", "copy", str(silent)],
        check=True,
    )
    d_short = tmp_path / "short-bad-probe"
    d_short.mkdir()
    s_short = PublicStream(
        media,
        video=twitch_video(lengthSeconds=300),
        download_plan=[{"media_path": silent, "size": 50_000_000}],
    )
    with pytest.raises(vod.VodUnavailable):
        s_short.download(d_short, max_total_bytes=500_000_000)
    assert len(s_short.downloads) == 1
    assert list(d_short.iterdir()) == [], list(d_short.iterdir())


def test_TV4_clip_download_enforces_min_duration_budget_and_probe_cleanup(media, tmp_path):
    clip_url = "https://clips.twitch.tv/CleanCanyonJump"

    # M09: Clip shorter than MIN_SOURCE_SECONDS (8s) is rejected before downloading.
    d_short = tmp_path / "clip-short"
    d_short.mkdir()
    s_short = PublicStream(media, other_media={clip_url: ("CleanCanyonJump", 5)})
    with s_short.client() as client:
        with pytest.raises(vod.VodUnavailable) as exc_short:
            vod.download_url(clip_url, d_short, client=client, ydl_factory=s_short.ydl, sleep=s_short.sleep)
    assert exc_short.value.code == "deleted_or_expired"
    assert s_short.downloads == []

    # M10: Clip whose estimated bytes exceed max_total_bytes is refused without starting a download.
    d_budget = tmp_path / "clip-budget"
    d_budget.mkdir()
    s_budget = PublicStream(
        media,
        other_media={clip_url: ("CleanCanyonJump", 240)},
        predicted_size=200_000_000,
    )
    with s_budget.client() as client:
        with pytest.raises(vod.VodUnavailable):
            vod.download_url(
                clip_url, d_budget, max_total_bytes=100_000_000,
                client=client, ydl_factory=s_budget.ydl, sleep=s_budget.sleep,
            )
    assert s_budget.downloads == []

    # M11: Clip that fails ffprobe (missing audio) is deleted from disk and raises VodUnavailable.
    silent = tmp_path / "clip_silent.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), "-an", "-c", "copy", str(silent)],
        check=True,
    )
    d_probe = tmp_path / "clip-probe"
    d_probe.mkdir()
    s_probe = PublicStream(
        media,
        other_media={clip_url: ("CleanCanyonJump", 30)},
        download_plan=[{"media_path": silent}],
    )
    with s_probe.client() as client:
        with pytest.raises(vod.VodUnavailable):
            vod.download_url(clip_url, d_probe, client=client, ydl_factory=s_probe.ydl, sleep=s_probe.sleep)
    assert len(s_probe.downloads) == 1
    assert list(d_probe.iterdir()) == [], list(d_probe.iterdir())


def test_TV4_TV10_channel_download_enforces_max_items_and_stops_on_rate_limit(media, tmp_path):
    vids = {
        "401001": twitch_video("401001", day=28, lengthSeconds=240),
        "401002": twitch_video("401002", day=27, lengthSeconds=240),
        "401003": twitch_video("401003", day=26, lengthSeconds=240),
    }
    other_media = {f"{TWITCH}/videos/{vid}": (vid, 240) for vid in vids}

    # M12: max_items=1 stops strictly after 1 item even when budget fits all 3 videos.
    d_cap = tmp_path / "ch-max-items"
    d_cap.mkdir()
    s_cap = PublicStream(
        media,
        video=None,
        videos=vids,
        archives=list(vids.values()),
        other_media=other_media,
        predicted_size=50_000_000,
        downloaded_sizes=(50_000_000, 50_000_000, 50_000_000),
    )
    with s_cap.client() as client:
        files = vod.download_url(
            f"{TWITCH}/{CHANNEL}", d_cap, max_items=1, max_total_bytes=1_500_000_000,
            client=client, ydl_factory=s_cap.ydl, sleep=s_cap.sleep,
        )
    assert len(files) == 1
    assert s_cap.download_urls == [f"{TWITCH}/videos/401001"]

    # M13: HTTP 429 rate_limited during channel download stops immediately and raises rate_limited.
    d_rl = tmp_path / "ch-rate-limit"
    d_rl.mkdir()
    s_rl = PublicStream(
        media,
        video=None,
        videos=vids,
        archives=list(vids.values()),
        other_media=other_media,
        predicted_size=50_000_000,
        download_plan=[
            {"error": "HTTP Error 429: Too Many Requests", "partial_bytes": 0},
            {"size": 50_000_000},
        ],
    )
    with s_rl.client() as client:
        with pytest.raises(vod.VodUnavailable) as exc_rl:
            vod.download_url(
                f"{TWITCH}/{CHANNEL}", d_rl, max_items=3, max_total_bytes=1_500_000_000,
                client=client, ydl_factory=s_rl.ydl, sleep=s_rl.sleep,
            )
    assert exc_rl.value.code == "rate_limited"
    assert s_rl.download_urls == [f"{TWITCH}/videos/401001"]


def test_TV4_disk_matches_returned_files_in_every_ending(media, tmp_path):
    silent = tmp_path / "ending_silent.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media[0]), "-an", "-c", "copy", str(silent)],
        check=True,
    )

    # Ending 1a: Over budget after complete download on FIRST stretch (300 MB <= 600 MB cap, > 250 MB budget).
    d_ob1 = tmp_path / "ending-ob-first"
    d_ob1.mkdir()
    s_ob1 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[{"size": 300_000_000}, {"size": 100_000_000}],
    )
    with pytest.raises(vod.VodUnavailable):
        s_ob1.download(d_ob1, max_total_bytes=250_000_000)
    assert len(s_ob1.downloads) == 1
    assert list(d_ob1.iterdir()) == [], list(d_ob1.iterdir())

    # Ending 1b: Over budget after complete download on LATER stretch.
    # Budget 450 MB, init_est 150 MB. Stretch 1 completes at 200 MB (kept; 250 MB left >= 200 MB measured rate).
    # Stretch 2 completes at 280 MB (200 + 280 = 480 MB > 450 MB budget) -> NOT returned and deleted from disk.
    # Stretch 3 must not start. Only stretch 1 remains in folder.
    d_ob2 = tmp_path / "ending-ob-later"
    d_ob2.mkdir()
    s_ob2 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 200_000_000},
            {"size": 280_000_000},
            {"size": 100_000_000},
        ],
    )
    files_ob2 = s_ob2.download(d_ob2, max_total_bytes=450_000_000)
    assert len(files_ob2) == 1, files_ob2
    assert len(s_ob2.downloads) == 2, len(s_ob2.downloads)
    assert files_ob2[0].stat().st_size == 200_000_000
    assert {p.resolve() for p in d_ob2.iterdir()} == {p.resolve() for p in files_ob2}

    # Ending 1c: Over budget after complete download on short whole VOD and on direct clip.
    d_ob_short = tmp_path / "ending-ob-short-vod"
    d_ob_short.mkdir()
    s_ob_short = PublicStream(
        media,
        video=twitch_video(lengthSeconds=240),
        predicted_size=150_000_000,
        download_plan=[{"size": 300_000_000}],
    )
    with pytest.raises(vod.VodUnavailable):
        s_ob_short.download(d_ob_short, max_total_bytes=250_000_000)
    assert list(d_ob_short.iterdir()) == [], list(d_ob_short.iterdir())

    clip_url = "https://clips.twitch.tv/CleanOverBudgetClip"
    d_ob_clip = tmp_path / "ending-ob-clip"
    d_ob_clip.mkdir()
    s_ob_clip = PublicStream(
        media,
        other_media={clip_url: ("CleanOverBudgetClip", 240)},
        predicted_size=150_000_000,
        download_plan=[{"size": 300_000_000}],
    )
    with s_ob_clip.client() as client:
        with pytest.raises(vod.VodUnavailable):
            vod.download_url(
                clip_url, d_ob_clip, max_total_bytes=250_000_000,
                client=client, ydl_factory=s_ob_clip.ydl, sleep=s_ob_clip.sleep,
            )
    assert list(d_ob_clip.iterdir()) == [], list(d_ob_clip.iterdir())

    # Ending 2: Failed playable-file check on first stretch (empty) and later stretch (only valid ones remain).
    d_pf1 = tmp_path / "ending-probe-first"
    d_pf1.mkdir()
    s_pf1 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[{"media_path": silent, "size": 150_000_000}] * 3,
    )
    with pytest.raises(vod.VodUnavailable):
        s_pf1.download(d_pf1, max_total_bytes=1_500_000_000)
    assert list(d_pf1.iterdir()) == [], list(d_pf1.iterdir())

    d_pf2 = tmp_path / "ending-probe-later"
    d_pf2.mkdir()
    s_pf2 = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"media_path": silent, "size": 150_000_000},
            {"size": 150_000_000},
        ],
    )
    files_pf2 = s_pf2.download(d_pf2, max_total_bytes=1_500_000_000)
    assert len(files_pf2) == 2
    assert {p.resolve() for p in d_pf2.iterdir()} == {p.resolve() for p in files_pf2}

    # Ending 3: Error in the middle with partial bytes -> only succeeding stretches remain, zero partial files.
    d_err = tmp_path / "ending-mid-err"
    d_err.mkdir()
    s_err = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000},
            {"error": "HTTP Error 503: Service Unavailable", "partial_bytes": 40_000_000, "partial_suffix": ".part"},
            {"size": 150_000_000},
        ],
    )
    files_err = s_err.download(d_err, max_total_bytes=1_500_000_000)
    assert len(files_err) == 2
    assert {p.resolve() for p in d_err.iterdir()} == {p.resolve() for p in files_err}

    # Ending 4: Rate limited on first stretch with partial bytes -> empty folder.
    d_rl = tmp_path / "ending-rl-first"
    d_rl.mkdir()
    s_rl = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"error": "HTTP Error 429: Too Many Requests", "partial_bytes": 30_000_000, "partial_suffix": ".part"},
            {"size": 150_000_000},
        ],
    )
    with pytest.raises(vod.VodUnavailable) as exc_rl:
        s_rl.download(d_rl, max_total_bytes=1_500_000_000)
    assert exc_rl.value.code == "rate_limited"
    assert list(d_rl.iterdir()) == [], list(d_rl.iterdir())

    # Ending 5: Full success (including stray sidecar files written during yt-dlp merge) ->
    # exactly the returned files remain, nothing else.
    d_ok = tmp_path / "ending-full-ok"
    d_ok.mkdir()
    s_ok = PublicStream(
        media,
        clips=_three_peak_clips(),
        predicted_size=150_000_000,
        download_plan=[
            {"size": 150_000_000, "extra_suffixes": [".f140.m4a"]},
            {"size": 150_000_000, "extra_suffixes": [".ytdl"]},
            {"size": 150_000_000},
        ],
    )
    files_ok = s_ok.download(d_ok, max_total_bytes=1_500_000_000)
    assert len(files_ok) == 3
    assert {p.resolve() for p in d_ok.iterdir()} == {p.resolve() for p in files_ok}
