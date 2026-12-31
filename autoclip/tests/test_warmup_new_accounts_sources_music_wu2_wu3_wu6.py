"""Spec-driven tests for warm-up rules WU2, WU3, and WU6 (autoclip/docs/INVARIANTS.md).

Written strictly from rules WU2, WU3, WU6, public signatures/docstrings, and neighbouring tests.
Uses real temporary SQLite databases, real accounts.yaml and warmup_sources.yaml files, real
post.post, loop.last_check, loop.post_stage, warmup.*, and real headless Chrome via realbrowser.py
against local route-intercepted HTML pages for TikTok and Instagram copyright check and disclosure UI.
"""
from __future__ import annotations

import contextlib
import json
import re
import sys
import tempfile
import time
import types
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from conftest import install_accepting_campaign_status, make_campaign
from loopclock import FakeClock
from realbrowser import patched_browser

UTC = timezone.utc
START = date(2026, 12, 22)
SEED = 20261228
PLATFORMS = ("youtube", "tiktok", "instagram")
POLICY = (
    "https://example.com/clipping-policy",
    "You may cut clips from our videos and post them on your own channel.",
)
CC_BY = (
    "https://creativecommons.org/licenses/by/4.0/",
    "Creative Commons Attribution licence (reuse allowed)",
)
CC_BY_SHORT = (
    "https://creativecommons.org/licenses/by/3.0/",
    "Released under CC BY 3.0",
)
DISCLOSURE_TAGS = ("#ad", "#sponsored", "#advertisement")
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da6360000002"
    "0001e221bc330000000049454e44ae426082"
)


@pytest.fixture(autouse=True)
def guards():
    """Allow local headless Chromium driver sockets/subprocesses; every browser context aborts external URLs."""
    return None


def video_url(tag: str) -> str:
    vid = (re.sub(r"[^A-Za-z0-9_-]", "", tag) + "00000000000")[:11]
    return f"https://www.youtube.com/watch?v={vid}"


def _fast_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)


def _make_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accounts: list[dict[str, Any]],
    *,
    now: datetime = datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
    yt_dlp_info: dict[str, dict[str, Any] | Exception] | None = None,
):
    home = tmp_path / "autoclip_home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(exist_ok=True)
    pub_home = tmp_path / "pub_home"
    pub_home.mkdir(exist_ok=True)
    pub_repo = tmp_path / "pub_repo"
    pub_repo.mkdir(exist_ok=True)

    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pub_home))
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(pub_repo))

    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "settings": {"timezone": "UTC", "min_gap_between_posts_min": 15, "publikclip_repo": str(pub_repo)},
                "accounts": accounts,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    clock = FakeClock(now).install(monkeypatch)
    install_accepting_campaign_status(monkeypatch)

    info_map: dict[str, Any] = dict(yt_dlp_info or {})

    class _FakeYDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            if url in info_map:
                v = info_map[url]
                if isinstance(v, Exception):
                    raise v
                return dict(v)
            return {"channel": "Open Lectures", "uploader": "Open Lectures", "webpage_url": url}

    fake_yt_dlp = types.ModuleType("yt_dlp")
    fake_yt_dlp.YoutubeDL = _FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_yt_dlp)

    from autoclip import config, db, loop, post, warmup

    cfg = config.load(home)
    conn = db.connect(cfg)
    return types.SimpleNamespace(
        home=home,
        cfg=cfg,
        conn=conn,
        clock=clock,
        db=db,
        loop=loop,
        post=post,
        warmup=warmup,
        info_map=info_map,
    )


def _acct(
    aid: str,
    platform: str,
    *,
    handle: str | None = None,
    schedule_start: str = START.isoformat(),
    disclosure: str = "branded_content",
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": aid,
        "platform": platform,
        "handle": handle or f"{aid}_handle",
        "niche": "podcasts",
        "created_at": "2026-12-20",
        "schedule_start": schedule_start,
        "active_hours": "00:00-23:59",
        "daily_cap": 4,
        "min_gap_minutes": 180,
        "active": True,
        "disclosure": disclosure,
    }
    if platform == "youtube":
        d["channel_id"] = "UC" + (re.sub(r"\W", "", aid) + "0" * 22)[:22]
    return d


def _seed_warmup(
    env,
    tmp_path: Path,
    cid: str,
    account_id: str,
    platform: str,
    *,
    person: str = "Ada Lovelace",
    url: str | None = None,
    moment: tuple[float, float] = (100.0, 130.0),
    evidence: tuple[str, str] = POLICY,
    caption: str = "A memorable moment from the talk",
    title: str = "Memorable talk moment",
    hashtags: list[str] | None = None,
    commercial_music: Any = False,
    no_commercial_music: Any = None,
    listed: bool = True,
    extra_clip_json: dict[str, Any] | None = None,
    evidence_json: Any = None,
    corrupt_evidence: bool = False,
) -> tuple[str, Path]:
    from autoclip.types import ClipRecord, Source

    src_url = url or video_url(f"wu{cid}")
    if listed:
        sources_path = env.home / "warmup_sources.yaml"
        existing = yaml.safe_load(sources_path.read_text(encoding="utf-8")) if sources_path.exists() else []
        if not isinstance(existing, list):
            existing = []
        item: dict[str, Any] = {
            "person": person,
            "accounts": [account_id],
            "url": src_url,
            "start": moment[0],
            "end": moment[1],
            "permission_url": evidence[0],
            "permission_quote": evidence[1],
            "why": "famous moment",
            "title": title,
        }
        if commercial_music is not None:
            item["commercial_music"] = commercial_music
        if no_commercial_music is not None:
            item["no_commercial_music"] = no_commercial_music
        existing.append(item)
        sources_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")

    clip_path = tmp_path / f"{cid}.mp4"
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode() * 128)
    if corrupt_evidence:
        clip_path.with_suffix(".evidence.json").write_text("{not-valid-json", encoding="utf-8")
    elif evidence_json is not None:
        clip_path.with_suffix(".evidence.json").write_text(json.dumps(evidence_json), encoding="utf-8")

    env.db.save_source(env.conn, Source("", str(clip_path) + ".src", f"sha-{cid}"))
    env.db.save_clip(
        env.conn,
        ClipRecord(
            id=cid,
            campaign_id="",
            source_sha256=f"sha-{cid}",
            path=str(clip_path),
            duration_s=float(moment[1] - moment[0]),
            score=85.0,
            best_platform=platform,
            originality=["context_card"],
            caption_preset="bold",
            card_style="a",
            phash="",
            caption_text=caption,
            title=title,
            hashtags=list(hashtags) if hashtags is not None else [f"#{re.sub(r'\W+', '', person)}", "#podcast"],
            segments=[{"start": float(moment[0]), "end": float(moment[1])}],
        ),
    )
    if extra_clip_json:
        raw = json.loads(env.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        raw.update(extra_clip_json)
        env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(raw), cid))

    env.conn.execute(
        "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, "
        "permission_url, permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            cid,
            account_id,
            f"item-{cid}",
            person,
            src_url,
            json.dumps([[moment[0], moment[1]]]),
            evidence[0],
            evidence[1],
            "famous moment",
            env.clock.now().isoformat(),
        ),
    )
    env.conn.commit()
    return cid, clip_path


def _seed_paid(env, tmp_path: Path, cid: str, platform: str, campaign_id: str = "cr-paid") -> tuple[str, Path]:
    from autoclip.types import ClipRecord, Source

    env.db.save_campaign(
        env.conn,
        make_campaign(
            id=campaign_id,
            url=f"https://www.contentrewards.example/c/{campaign_id}",
            title="Paid Podcast Campaign",
            platforms=["youtube", "tiktok", "instagram"],
            cpm_by_platform={"youtube": 4.0, "tiktok": 4.0, "instagram": 4.0},
            required_tags=[],
            required_mentions=[],
            ends_at="2027-06-01T00:00:00+00:00",
        ),
        "picked",
    )
    clip_path = tmp_path / f"{cid}.mp4"
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode() * 128)
    env.db.save_source(env.conn, Source(campaign_id, str(clip_path) + ".src", f"sha-{cid}"))
    env.db.save_clip(
        env.conn,
        ClipRecord(
            id=cid,
            campaign_id=campaign_id,
            source_sha256=f"sha-{cid}",
            path=str(clip_path),
            duration_s=30.0,
            score=90.0,
            best_platform=platform,
            originality=["context_card"],
            caption_preset="bold",
            card_style="a",
            phash="",
            caption_text="Check out this great podcast moment",
            title="Great podcast moment",
            hashtags=["#podcast", "#clips"],
            segments=[{"start": 0.0, "end": 30.0}],
        ),
    )
    env.conn.commit()
    return cid, clip_path


def _call_post(env, platform: str, account_id: str, cid: str, video_path: Path | str, caption: str,
               hashtags: list[str], cover: str | None = None, **kw):
    key = f"{cid}:{account_id}"
    env.conn.execute(
        "INSERT OR IGNORE INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?, 'pending')",
        (cid, account_id, platform, key),
    )
    env.conn.commit()
    return env.post.post(env.cfg, platform, account_id, str(video_path), caption, hashtags, cover, key, **kw)


def _last_check_errors(env, acct, cid: str, caption: str | None = None, tags: list[str] | None = None, title: str | None = None) -> list[str]:
    clip = env.db.get_clip(env.conn, cid)
    camp = env.warmup.campaign_for(env.conn, cid, acct)
    if camp is None:
        return ["no warmup campaign"]
    camp_errs, clip_errs = env.loop.last_check(
        env.conn,
        acct,
        clip,
        camp,
        clip.caption_text if caption is None else caption,
        list(clip.hashtags) if tags is None else tags,
        clip.title if title is None else title,
    )
    return list(camp_errs) + list(clip_errs)


def _install_stub_uploaders(monkeypatch: pytest.MonkeyPatch, env) -> list[dict[str, Any]]:
    """Stand-in uploaders capturing the exact handed text and paid flags at the outermost upload boundary."""
    from autoclip.post import browser as B, instagram as ig, tiktok as tk, youtube as yt

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(env.post, "public_check", lambda url: True)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

    @contextlib.contextmanager
    def _open_profile(profile_dir, **_kw):
        yield None, types.SimpleNamespace(account_id=Path(profile_dir).name)

    @contextlib.contextmanager
    def _locks(_home, _key, **_kw):
        yield

    monkeypatch.setattr(B, "open_profile", _open_profile)
    monkeypatch.setattr(B, "browser_locks", _locks)
    monkeypatch.setattr(env.post, "open_profile", _open_profile, raising=False)
    monkeypatch.setattr(env.post, "browser_locks", _locks, raising=False)

    def _yt(ctx, page, *, video, title, description, cover=None, expected_channel=None,
            evidence_dir=None, mark_unknown=None, paid_promotion=False, **kw):
        if mark_unknown:
            mark_unknown()
        calls.append({
            "platform": "youtube",
            "title": title,
            "description": description,
            "caption": f"{title}\n{description}",
            "paid": bool(paid_promotion),
        })
        pid = f"ytc{len(calls):08d}"
        return B.Outcome(post_url=f"https://www.youtube.com/shorts/{pid}", post_id=pid, notes=[])

    def _tk(ctx, page, *, video_path, caption, expected_handle, is_paid=False, mark_unknown=None, **kw):
        if mark_unknown:
            mark_unknown()
        calls.append({
            "platform": "tiktok",
            "caption": caption,
            "paid": bool(is_paid),
            "kw": dict(kw),
        })
        pid = f"741199990000{len(calls):07d}"
        return B.Outcome(post_url=f"https://www.tiktok.com/@{expected_handle}/video/{pid}", post_id=pid, notes=[])

    def _ig(ctx, page, *, video, caption, cover, expected_handle, evidence_dir, mark_unknown, **kw):
        if mark_unknown:
            mark_unknown()
        calls.append({
            "platform": "instagram",
            "caption": caption,
            "paid": False,
            "kw": dict(kw),
        })
        pid = f"igc{len(calls):08d}"
        return B.Outcome(post_url=f"https://www.instagram.com/reel/{pid}/", post_id=pid, notes=[])

    monkeypatch.setattr(yt, "upload_short", _yt)
    monkeypatch.setattr(tk, "upload_video", _tk)
    monkeypatch.setattr(ig, "upload_reel", _ig)
    return calls


# ==============================================================================
# Local real-browser sites for TikTok Studio & Instagram upload copyright check
# ==============================================================================


class LocalTikTokCopyrightSite:
    """Local TikTok Studio upload site served via Playwright route interception (zero network)."""

    HOST = "www.tiktok.com"

    def __init__(
        self,
        *,
        handle: str = "tt_wu_acct",
        has_copyright_toggle: bool = True,
        initial_copyright_text: str = "",
        after_toggle_text: str = "No issues found",
        delayed_text: str | None = None,
        delay_ms: int = 0,
        initial_disclosure_on: bool = False,
        video_id: str = "7411888877776666555",
    ) -> None:
        self.handle = handle
        self.has_copyright_toggle = has_copyright_toggle
        self.initial_copyright_text = initial_copyright_text
        self.after_toggle_text = after_toggle_text
        self.delayed_text = delayed_text
        self.delay_ms = delay_ms
        self.initial_disclosure_on = initial_disclosure_on
        self.video_id = video_id
        self.events: list[tuple[str, str]] = []
        self.last_post_state: dict[str, Any] = {}
        self.profile_videos: list[tuple[str, str]] = []

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def event_names(self) -> list[str]:
        return [e[0] for e in self.events]

    def _upload_html(self) -> str:
        hydration = json.dumps({"__DEFAULT_SCOPE__": {"webapp.app-context": {"user": {"uniqueId": self.handle}}}})
        disc_checked = "true" if self.initial_disclosure_on else "false"
        disc_disp = "block" if self.initial_disclosure_on else "none"
        if self.has_copyright_toggle:
            cp_html = f"""
            <div class="field-group" id="copyright-group">
              <div class="copyright-row">
                <label for="copyright-switch">Run a copyright check</label>
                <button id="copyright-switch" type="button" role="switch"
                        aria-label="Run a copyright check" aria-checked="false">Run a copyright check</button>
              </div>
              <p class="helper">We'll check your video for potential copyright infringements on used sounds.</p>
              <div id="copyright-status" role="status">{self.initial_copyright_text}</div>
            </div>
            """
        else:
            cp_html = ""

        cfg = json.dumps({
            "after_toggle_text": self.after_toggle_text,
            "delayed_text": self.delayed_text,
            "delay_ms": self.delay_ms,
        })
        return f"""<!doctype html><html><head><meta charset="utf-8"><title>TikTok Studio</title>
<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{hydration}</script>
<style>.hidden{{display:none}}</style>
</head><body>
<header><nav aria-label="Primary navigation"><a href="/@{self.handle}">@{self.handle}</a></nav></header>
<main>
  <section id="upload-area">
    <button type="button" id="select-video-btn">Select video</button>
    <input type="file" id="file-input" accept="video/*,video/mp4">
    <div id="upload-status" role="status"></div>
  </section>
  <section id="details-area" class="hidden">
    <div class="field-group">
      <label for="caption-box">Caption</label>
      <div id="caption-box" role="textbox" aria-label="Caption" contenteditable="true" data-contents="true"></div>
    </div>
    <div class="field-group">
      <label for="vis-select">Who can watch this video</label>
      <select id="vis-select" aria-label="Who can watch this video">
        <option value="Everyone" selected>Everyone</option>
        <option value="Friends">Friends</option>
        <option value="Only you">Only you</option>
      </select>
    </div>
    <div class="field-group" id="disclosure-group">
      <label for="disclosure-switch">Disclose video content</label>
      <button id="disclosure-switch" type="button" role="switch"
              aria-label="Disclose video content" aria-checked="{disc_checked}">Disclose video content</button>
      <div id="disclosure-options" style="display:{disc_disp}">
        <label><input type="checkbox" id="opt-your-brand" aria-label="Your brand"> Your brand</label>
        <label><input type="checkbox" id="opt-branded" aria-label="Branded content"> Branded content</label>
      </div>
    </div>
    {cp_html}
    <button id="post-btn" type="button" disabled>Post</button>
    <div id="post-result" role="status"></div>
  </section>
</main>
<script>
const CFG = {cfg};
const beacon = (n, d) => fetch('/__t/' + n + '?d=' + encodeURIComponent(d || ''), {{keepalive: true}}).catch(() => {{}});
const fileInput = document.getElementById('file-input');
const details = document.getElementById('details-area');
const postBtn = document.getElementById('post-btn');
const capBox = document.getElementById('caption-box');
const discSwitch = document.getElementById('disclosure-switch');
const discOpts = document.getElementById('disclosure-options');
const optBrand = document.getElementById('opt-your-brand');
const optBranded = document.getElementById('opt-branded');
const visSelect = document.getElementById('vis-select');
const cpSwitch = document.getElementById('copyright-switch');
const cpStatus = document.getElementById('copyright-status');

fileInput.addEventListener('change', () => {{
  beacon('file_selected', 'ok');
  details.classList.remove('hidden');
  document.getElementById('upload-status').textContent = 'Uploaded';
  postBtn.disabled = false;
}});

discSwitch.addEventListener('click', () => {{
  const next = discSwitch.getAttribute('aria-checked') !== 'true';
  discSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
  discOpts.style.display = next ? 'block' : 'none';
  if (!next) {{ optBrand.checked = false; optBranded.checked = false; }}
  beacon('disclosure_toggle', next ? 'on' : 'off');
}});

if (cpSwitch) {{
  cpSwitch.addEventListener('click', () => {{
    const next = cpSwitch.getAttribute('aria-checked') !== 'true';
    cpSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
    beacon('copyright_toggle', next ? 'on' : 'off');
    if (next && cpStatus) {{
      cpStatus.textContent = CFG.after_toggle_text;
      if (CFG.delayed_text !== null) {{
        setTimeout(() => {{ cpStatus.textContent = CFG.delayed_text; }}, CFG.delay_ms);
      }}
    }}
  }});
}}

postBtn.addEventListener('click', () => {{
  const state = {{
    caption: capBox.innerText || '',
    visibility: visSelect.value,
    disclosure_on: discSwitch.getAttribute('aria-checked') === 'true',
    your_brand: !!optBrand.checked,
    branded_content: !!optBranded.checked,
    copyright_on: cpSwitch ? cpSwitch.getAttribute('aria-checked') === 'true' : false,
  }};
  beacon('post_click', JSON.stringify(state));
  document.getElementById('post-result').textContent = 'Your video has been uploaded';
}});
</script></body></html>"""

    def _profile_html(self) -> str:
        items = "".join(
            f'<div data-e2e="user-post-item"><a href="/@{self.handle}/video/{vid}">{cap}</a></div>'
            for vid, cap in self.profile_videos
        )
        return f"<!doctype html><html><body><h1>@{self.handle}</h1><main>{items}</main></body></html>"

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != self.HOST:
            route.abort()
            return
        if u.path.startswith("/__t/"):
            name = u.path[len("/__t/"):]
            data = (parse_qs(u.query).get("d") or [""])[0]
            self.events.append((name, data))
            if name == "post_click":
                try:
                    self.last_post_state = json.loads(data)
                except Exception:
                    self.last_post_state = {}
                self.profile_videos.insert(0, (self.video_id, self.last_post_state.get("caption", "")))
            route.fulfill(status=204, body="")
            return
        if "upload" in u.path:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._upload_html())
        elif u.path.startswith(f"/@{self.handle}"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._profile_html())
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._upload_html())


class LocalInstagramCopyrightSite:
    """Local Instagram web upload dialog served via Playwright route interception (zero network)."""

    HOST = "www.instagram.com"

    def __init__(
        self,
        *,
        handle: str = "ig_wu_acct",
        copyright_banner: str = "",
        reel_code: str = "IgWuCode001",
    ) -> None:
        self.handle = handle
        self.copyright_banner = copyright_banner
        self.reel_code = reel_code
        self.events: list[tuple[str, str]] = []
        self.shared_caption: str = ""

    def install(self, ctx) -> None:
        ctx.add_cookies([{"name": "ds_user_id", "value": "5151", "url": f"https://{self.HOST}/"}])
        ctx.route("**/*", self._route)

    def event_names(self) -> list[str]:
        return [e[0] for e in self.events]

    def _home_html(self) -> str:
        banner_js = json.dumps(self.copyright_banner)
        return f"""<!doctype html><html><head><meta charset="utf-8"><title>Instagram</title>
<style>
#root [role=dialog]{{position:fixed;left:220px;top:40px;width:540px;height:440px;background:#fff;border:1px solid #888;padding:12px}}
</style></head><body>
<nav>
  <a href="/{self.handle}/" role="link"><div aria-selected="false"><img src="/images/avatar.png" alt="{self.handle}'s profile picture"></div><span>Profile</span></a>
  <a href="#" id="create-btn" role="link"><svg aria-label="New post" role="img" width="24" height="24"></svg><span>Create</span></a>
</nav>
<div id="root"></div>
<script>
const BANNER = {banner_js};
const beacon = (n, d) => fetch('/__t/' + n + '?d=' + encodeURIComponent(d || ''), {{keepalive: true}}).catch(() => {{}});
const root = document.getElementById('root');
document.getElementById('create-btn').addEventListener('click', (e) => {{
  e.preventDefault();
  beacon('create_click', 'ok');
  const dlg = document.createElement('div');
  dlg.setAttribute('role', 'dialog');
  dlg.innerHTML = '<div class="_ac76"><div role="heading" aria-level="1">Create new post</div></div>'
                + '<input type="file" accept="video/mp4,video/quicktime">';
  root.appendChild(dlg);
  let stage = 0;
  dlg.querySelector('input').addEventListener('change', () => {{
    beacon('file_selected', 'ok');
    const head = dlg.querySelector('._ac76');
    head.querySelector('[role=heading]').textContent = 'Crop';
    const btn = document.createElement('div');
    btn.setAttribute('role', 'button'); btn.tabIndex = 0; btn.textContent = 'Next';
    head.appendChild(btn);
    btn.addEventListener('click', () => {{
      if (stage === 0) {{
        head.querySelector('[role=heading]').textContent = 'Edit';
        stage = 1;
      }} else if (stage === 1) {{
        head.querySelector('[role=heading]').textContent = 'Create new post';
        btn.textContent = 'Share';
        stage = 2;
        const ed = document.createElement('div');
        ed.setAttribute('contenteditable', 'true');
        ed.setAttribute('role', 'textbox');
        ed.setAttribute('aria-label', 'Write a caption...');
        ed.setAttribute('data-lexical-editor', 'true');
        ed.style.cssText = 'border:1px solid #000;min-height:48px;margin:8px';
        dlg.appendChild(ed);
        if (BANNER) {{
          const note = document.createElement('div');
          note.setAttribute('role', 'alert');
          note.id = 'ig-copyright-notice';
          note.textContent = BANNER;
          dlg.appendChild(note);
        }}
      }} else if (stage === 2) {{
        const cap = (dlg.querySelector('[role=textbox]') || {{innerText: ''}}).innerText || '';
        beacon('share_click', cap);
        fetch('/api/v1/media/configure_to_clips/', {{method: 'POST', body: JSON.stringify({{caption: cap}})}})
          .then((r) => r.json())
          .then(() => {{
            dlg.innerHTML = '<div role="heading" aria-level="1">Reel shared</div><p>Your reel has been shared.</p>';
          }});
        stage = 3;
      }}
    }});
  }});
}});
</script></body></html>"""

    def _profile_html(self) -> str:
        return (
            f'<!doctype html><html><body><h1>{self.handle}</h1>'
            f'<main><a href="/reel/{self.reel_code}/">{self.shared_caption}</a></main></body></html>'
        )

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != self.HOST:
            route.abort()
            return
        if u.path.startswith("/__t/"):
            name = u.path[len("/__t/"):]
            data = (parse_qs(u.query).get("d") or [""])[0]
            self.events.append((name, data))
            if name == "share_click":
                self.shared_caption = data
            route.fulfill(status=204, body="")
            return
        if u.path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._home_html())
        elif u.path.startswith("/images/"):
            route.fulfill(status=200, content_type="image/png", body=PNG_1X1)
        elif u.path.startswith("/api/v1/media/configure"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "status": "ok",
                    "code": self.reel_code,
                    "shortcode": self.reel_code,
                    "media": {
                        "code": self.reel_code,
                        "shortcode": self.reel_code,
                        "pk": "99887766",
                        "id": "99887766_5151",
                        "user": {"pk": "5151", "username": self.handle},
                        "caption": {"text": self.shared_caption},
                    },
                }),
            )
        elif u.path.startswith(f"/{self.handle}"):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._profile_html())
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body>ok</body></html>")


# ==============================================================================
# WU2: Reusable sources only, preserved permission columns, required CC BY credit
# ==============================================================================


def test_wu2_load_items_validates_required_fields_and_rejects_non_evidence(tmp_path, monkeypatch):
    """WU2: warmup_sources.yaml only loads items with person, http(s) url, http(s) permission_url,
    and a real non-empty permission_quote (explicit clipping permission or CC BY)."""
    env = _make_home(
        tmp_path,
        monkeypatch,
        [_acct("yt1", "youtube"), _acct("tt1", "tiktok"), _acct("ig1", "instagram")],
    )
    try:
        raw_items = [
            {
                "person": "Ada Lovelace",
                "accounts": ["yt1", "tt1", "ig1"],
                "url": video_url("validexp001"),
                "start": 10,
                "end": 40,
                "permission_url": POLICY[0],
                "permission_quote": POLICY[1],
                "why": "famous story",
                "commercial_music": False,
            },
            {
                "person": "Grace Hopper",
                "accounts": ["yt1", "tt1", "ig1"],
                "url": video_url("validcc0002"),
                "start": 50,
                "end": 80,
                "permission_url": CC_BY[0],
                "permission_quote": CC_BY[1],
                "why": "nanosecond demo",
                "commercial_music": False,
            },
            {"person": "", "accounts": ["yt1"], "url": video_url("bad00000001"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": POLICY[1], "why": "story", "commercial_music": False},
            {"person": "Bad Url", "accounts": ["yt1"], "url": "ftp://example.com/v.mp4", "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": POLICY[1], "why": "story", "commercial_music": False},
            {"person": "Bad Perm Url", "accounts": ["yt1"], "url": video_url("bad00000002"), "start": 10, "end": 40, "permission_url": "mailto:owner@example.com", "permission_quote": POLICY[1], "why": "story", "commercial_music": False},
            {"person": "Fair Use", "accounts": ["yt1"], "url": video_url("bad00000003"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": "fair use", "why": "story", "commercial_music": False},
            {"person": "Everyone Clips", "accounts": ["yt1"], "url": video_url("bad00000006"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": "everyone clips them", "why": "story", "commercial_music": False},
            {"person": "Everyone Does", "accounts": ["yt1"], "url": video_url("bad00000007"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": "everyone does it", "why": "story", "commercial_music": False},
            {"person": "Todo Quote", "accounts": ["yt1"], "url": video_url("bad00000004"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": "TODO", "why": "story", "commercial_music": False},
            {"person": "Empty Quote", "accounts": ["yt1"], "url": video_url("bad00000005"), "start": 10, "end": 40, "permission_url": POLICY[0], "permission_quote": "", "why": "story", "commercial_music": False},
        ]
        (env.home / "warmup_sources.yaml").write_text(yaml.safe_dump(raw_items, sort_keys=False), encoding="utf-8")

        loaded, skipped = env.warmup.load_items(env.cfg, env.clock.now())
        assert [it.person for it in loaded] == ["Ada Lovelace", "Grace Hopper"]
        assert len(skipped) == 8
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu2_permission_columns_preserved_intact_across_posting(tmp_path, monkeypatch, platform):
    """WU2: All six warmups permission columns (person, source_url, permission_url, permission_quote,
    moment_json, why) remain intact after posting on every platform."""
    aid = f"{platform[:2]}_perm"
    env = _make_home(tmp_path, monkeypatch, [_acct(aid, platform)])
    try:
        _install_stub_uploaders(monkeypatch, env)
        cid, path = _seed_warmup(
            env,
            tmp_path,
            f"perm_{platform}",
            aid,
            platform,
            person="Ada Lovelace",
            url=video_url(f"perm{platform[:4]}"),
            moment=(10.0, 40.0),
            evidence=POLICY,
            commercial_music=False,
        )
        before = dict(
            env.conn.execute(
                "SELECT person, source_url, permission_url, permission_quote, moment_json, why "
                "FROM warmups WHERE clip_id=?",
                (cid,),
            ).fetchone()
        )
        res = _call_post(env, platform, aid, cid, path, "Clean warmup caption", ["#podcast"])
        assert res.status == "published", res
        after = dict(
            env.conn.execute(
                "SELECT person, source_url, permission_url, permission_quote, moment_json, why "
                "FROM warmups WHERE clip_id=?",
                (cid,),
            ).fetchone()
        )
        assert after == before
        assert all(after[col] for col in ("person", "source_url", "permission_url", "permission_quote", "moment_json", "why"))
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu2_cc_by_credit_refused_by_last_check_and_post_and_handed_verbatim(tmp_path, monkeypatch, platform):
    """WU2: For CC BY sources on every platform, loop.last_check and post.post refuse any clip missing
    warmup.cc_credit_for, and when present the credit line is handed verbatim to the site."""
    aid = f"{platform[:2]}_cc"
    src_url = video_url("ccsource001")
    env = _make_home(
        tmp_path,
        monkeypatch,
        [_acct(aid, platform)],
        yt_dlp_info={src_url: {"channel": "MIT OpenCourseWare", "uploader": "MIT OpenCourseWare"}},
    )
    try:
        calls = _install_stub_uploaders(monkeypatch, env)
        env.warmup.note_channel(env.conn, src_url)

        cid_miss, path_miss = _seed_warmup(
            env,
            tmp_path,
            f"ccmiss_{platform}",
            aid,
            platform,
            person="Grace Hopper",
            url=src_url,
            moment=(10.0, 40.0),
            evidence=CC_BY,
            caption="A brilliant explanation with no credit line",
            commercial_music=False,
        )
        credit = env.warmup.cc_credit_for(env.conn, cid_miss)
        assert credit and "MIT OpenCourseWare" in credit, f"expected CC credit naming channel, got {credit!r}"

        acct = env.cfg.accounts[0]
        lc = _last_check_errors(env, acct, cid_miss)
        assert lc, f"loop.last_check allowed CC BY clip missing credit on {platform}"

        res_miss = _call_post(env, platform, aid, cid_miss, path_miss, "A brilliant explanation with no credit line", ["#GraceHopper", "#science"])
        assert res_miss.status == "failed_safe", f"post.post allowed CC BY clip missing credit on {platform}: {res_miss}"
        assert "AttributeError" not in (res_miss.error or ""), f"unexpected crash instead of CC credit refusal: {res_miss}"
        assert calls == [], "upload must not run when CC BY credit line is missing"

        caption_with_credit = f"A brilliant explanation of the concept.\n\n{credit}"
        cid_ok, path_ok = _seed_warmup(
            env,
            tmp_path,
            f"ccok_{platform}",
            aid,
            platform,
            person="Grace Hopper",
            url=src_url,
            moment=(80.0, 110.0),
            evidence=CC_BY_SHORT,
            caption=caption_with_credit,
            commercial_music=False,
        )
        assert _last_check_errors(env, acct, cid_ok) == []

        res_ok = _call_post(env, platform, aid, cid_ok, path_ok, caption_with_credit, ["#GraceHopper", "#science"])
        assert res_ok.status == "published", res_ok
        assert len(calls) == 1
        assert credit in calls[0]["caption"], f"verbatim CC BY credit missing from handed caption on {platform}: {calls[0]}"
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu2_cc_by_credit_refused_by_warmup_ready(tmp_path, monkeypatch, platform):
    """WU2: warmup.ready refuses any Creative Commons Attribution warm-up clip whose caption omits cc_credit_for."""
    aid = f"{platform[:2]}_ccr"
    src_url = video_url("ccready0001")
    env = _make_home(
        tmp_path,
        monkeypatch,
        [_acct(aid, platform)],
        yt_dlp_info={src_url: {"channel": "MIT OpenCourseWare", "uploader": "MIT OpenCourseWare"}},
    )
    try:
        env.warmup.note_channel(env.conn, src_url)
        cid_miss, _ = _seed_warmup(
            env,
            tmp_path,
            f"ccrmiss_{platform}",
            aid,
            platform,
            person="Grace Hopper",
            url=src_url,
            moment=(10.0, 40.0),
            evidence=CC_BY,
            caption="Explanation missing credit line",
            commercial_music=False,
        )
        acct = env.cfg.accounts[0]
        assert cid_miss not in [c.id for c, _camp in env.warmup.ready(env.conn, env.cfg, acct)[0]]
    finally:
        env.conn.close()


def test_wu2_cc_by_with_unknown_channel_or_unlisted_source_refused(tmp_path, monkeypatch):
    """WU2: CC BY with unknown channel is refused; footage removed from warmup_sources.yaml is refused."""
    unknown_url = video_url("unkchan0001")
    env = _make_home(
        tmp_path,
        monkeypatch,
        [_acct("tt_unk", "tiktok")],
        yt_dlp_info={unknown_url: RuntimeError("lookup failed")},
    )
    try:
        calls = _install_stub_uploaders(monkeypatch, env)
        cid_unk, path_unk = _seed_warmup(
            env,
            tmp_path,
            "cc_unk",
            "tt_unk",
            "tiktok",
            url=unknown_url,
            evidence=CC_BY,
            caption="Creative Commons clip without known channel",
            commercial_music=False,
        )
        acct = env.cfg.accounts[0]
        assert cid_unk not in [c.id for c, _camp in env.warmup.ready(env.conn, env.cfg, acct)[0]]
        assert _last_check_errors(env, acct, cid_unk)
        res = _call_post(env, "tiktok", "tt_unk", cid_unk, path_unk, "Caption", [])
        assert res.status == "failed_safe"
        assert calls == []

        # Unlisted footage (not in warmup_sources.yaml) must be refused
        cid_unlisted, path_unlisted = _seed_warmup(
            env,
            tmp_path,
            "unlisted1",
            "tt_unk",
            "tiktok",
            url=video_url("notlisted01"),
            evidence=POLICY,
            listed=False,
        )
        assert cid_unlisted not in [c.id for c, _camp in env.warmup.ready(env.conn, env.cfg, acct)[0]]
        assert _last_check_errors(env, acct, cid_unlisted)
        res2 = _call_post(env, "tiktok", "tt_unk", cid_unlisted, path_unlisted, "Caption", [])
        assert res2.status == "failed_safe"
        assert calls == []
    finally:
        env.conn.close()


@seed(SEED)
@settings(
    max_examples=20,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    is_cc=st.booleans(),
    channel_known=st.booleans(),
    include_credit=st.booleans(),
    bad_field=st.sampled_from(["none", "person", "url", "permission_url", "permission_quote"]),
)
def test_wu2_property_source_validation_and_cc_credit_gate(
    monkeypatch, platform, is_cc, channel_known, include_credit, bad_field
):
    """WU2 property: source items are accepted iff all 4 permission fields are valid, and CC BY clips
    are accepted across every platform iff channel is known and verbatim credit line appears in caption."""
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        src_url = video_url("wu2prop0001")
        yt_info = (
            {src_url: {"channel": "Public Science", "uploader": "Public Science"}}
            if channel_known
            else {src_url: RuntimeError("no metadata")}
        )
        env = _make_home(td_path, monkeypatch, [_acct("wu2_a", platform)], yt_dlp_info=yt_info)
        try:
            # 1. Test warmup_sources.yaml validation
            entry = {
                "person": "" if bad_field == "person" else "Carl Sagan",
                "accounts": ["wu2_a"],
                "url": "file:///clip.mp4" if bad_field == "url" else src_url,
                "start": 10,
                "end": 40,
                "permission_url": "not-a-url" if bad_field == "permission_url" else (CC_BY[0] if is_cc else POLICY[0]),
                "permission_quote": "fair use" if bad_field == "permission_quote" else (CC_BY[1] if is_cc else POLICY[1]),
                "commercial_music": False,
            }
            (env.home / "warmup_sources.yaml").write_text(yaml.safe_dump([entry], sort_keys=False), encoding="utf-8")
            loaded, skipped = env.warmup.load_items(env.cfg, env.clock.now())
            if bad_field == "none":
                assert len(loaded) == 1 and skipped == []
            else:
                assert loaded == [] and len(skipped) == 1
                return

            # 2. Test CC BY credit enforcement at ready, last_check, and post.post
            if channel_known:
                env.warmup.note_channel(env.conn, src_url)
            calls = _install_stub_uploaders(monkeypatch, env)
            cid, path = _seed_warmup(
                env,
                td_path,
                "pclip",
                "wu2_a",
                platform,
                person="Carl Sagan",
                url=src_url,
                moment=(10.0, 40.0),
                evidence=CC_BY if is_cc else POLICY,
                caption="Base caption text",
                commercial_music=False,
                listed=False,  # already written above
            )
            credit = env.warmup.cc_credit_for(env.conn, cid)
            caption = f"Base caption text\n{credit}" if (include_credit and credit) else "Base caption text"
            raw = json.loads(env.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
            raw["caption_text"] = caption
            env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(raw), cid))
            env.conn.commit()

            acct = env.cfg.accounts[0]
            should_allow = (not is_cc) or (channel_known and include_credit and bool(credit))
            in_ready = cid in [c.id for c, _camp in env.warmup.ready(env.conn, env.cfg, acct)[0]]
            lc_err = _last_check_errors(env, acct, cid, caption=caption)
            res = _call_post(env, platform, "wu2_a", cid, path, caption, ["#CarlSagan", "#science"])

            if should_allow:
                assert in_ready
                assert lc_err == []
                assert res.status == "published"
                if is_cc:
                    assert credit in calls[0]["caption"]
            else:
                assert not in_ready
                assert lc_err
                assert res.status == "failed_safe"
                assert calls == []
        finally:
            env.conn.close()


# ==============================================================================
# WU3: Pre-publish copyright check & no-commercial-music fallback (TikTok & IG)
# ==============================================================================


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", "absent"),
        ("Run a copyright check\nWe'll check your video for potential copyright infringements on used sounds.", "absent"),
        ("No issues found", "clean"),
        ("No copyright issues found", "clean"),
        ("Checking...", "checking"),
        ("Checking your video for copyright issues", "checking"),
        ("Copyright infringement detected in your sound", "claim"),
        ("Audio muted due to copyright claim", "claim"),
        ("Your video received a copyright strike", "strike"),
        ("Unable to run copyright check right now", "unavailable"),
        ("Copyright check is unavailable", "unavailable"),
        ("Unexpected audio review status 99", "unknown"),
    ],
)
def test_wu3_tiktok_copyright_result_all_seven_outcomes(text, expected):
    """WU3: TikTok copyright_result classifies all 7 outcomes accurately and never mistakes toggle label for clean."""
    from autoclip.post import tiktok as tk

    assert tk.copyright_result(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", "absent"),
        ("No copyright issues found", "clean"),
        ("Checking copyright...", "checking"),
        ("Your video may contain copyrighted audio", "claim"),
        ("Audio muted due to copyright claim", "claim"),
        ("Account received a copyright strike", "strike"),
        ("Copyright check unavailable", "unavailable"),
        ("Unrecognized rights notice code 77", "unknown"),
    ],
)
def test_wu3_instagram_copyright_result_all_seven_outcomes(text, expected):
    """WU3: Instagram copyright_result classifies all 7 outcomes accurately."""
    from autoclip.post import instagram as ig

    assert ig.copyright_result(text) == expected


@pytest.mark.parametrize(
    "case,has_toggle,after_text,delayed_text,commercial_music,expect_status,expect_prefix,expect_excluded,expect_stopped,expect_notice",
    [
        ("clean", True, "No issues found", None, None, "published", "", False, False, False),
        ("checking_then_clean", True, "Checking...", "No issues found", None, "published", "", False, False, False),
        ("checking_timeout", True, "Checking...", None, None, "failed_safe", "CHECKS_SLOW", False, False, False),
        ("claim", True, "Copyright infringement detected on used sound", None, False, "failed_safe", "REFUSED_COPYRIGHT", True, True, False),
        ("strike", True, "Copyright strike detected", None, False, "failed_safe", "REFUSED_COPYRIGHT", True, True, False),
        ("unknown", True, "Unrecognized audio status pending review", None, False, "failed_safe", "REFUSED_CHECKS", True, False, True),
        ("absent_without_no_music", False, "", None, None, "failed_safe", "REFUSED_NO_CHECK", True, False, True),
        ("absent_with_no_music", False, "", None, False, "published", "", False, False, False),
        ("unavailable_without_no_music", True, "Copyright check is unavailable", None, None, "failed_safe", "REFUSED_NO_CHECK", True, False, True),
        ("unavailable_with_no_music", True, "Copyright check is unavailable", None, False, "published", "", False, False, False),
    ],
)
def test_wu3_tiktok_real_browser_copyright_outcomes_and_db_reactions(
    tmp_path,
    monkeypatch,
    case,
    has_toggle,
    after_text,
    delayed_text,
    commercial_music,
    expect_status,
    expect_prefix,
    expect_excluded,
    expect_stopped,
    expect_notice,
):
    """WU3: Real headless Chrome TikTok upload tests every copyright check outcome and verifies post.post
    plus warmup.after_failed reactions (publish vs refuse before Post/mark_unknown, clip exclusion,
    source claimed, account warm-ups stopped, owner notice)."""
    _fast_browser(monkeypatch)
    from autoclip.post import tiktok as tk

    env = _make_home(tmp_path, monkeypatch, [_acct("tt_cp", "tiktok", handle="tt_wu_acct")])
    try:
        monkeypatch.setattr(env.post, "public_check", lambda url: True)
        # Keep timeout short for checking_timeout test while still real polling
        orig_upload = tk.upload_video

        def _short_timeout(*a, **kw):
            kw["copyright_timeout_s"] = 0.6
            kw["upload_timeout_s"] = 12.0
            return orig_upload(*a, **kw)

        monkeypatch.setattr(tk, "upload_video", _short_timeout)

        cid, path = _seed_warmup(
            env,
            tmp_path,
            f"tt_{case}",
            "tt_cp",
            "tiktok",
            commercial_music=commercial_music,
        )
        site = LocalTikTokCopyrightSite(
            handle="tt_wu_acct",
            has_copyright_toggle=has_toggle,
            after_toggle_text=after_text,
            delayed_text=delayed_text,
            delay_ms=150 if delayed_text else 0,
        )

        with patched_browser(monkeypatch, site):
            res = _call_post(env, "tiktok", "tt_cp", cid, path, f"Warmup clip {case}", ["#story"])

        assert res.status == expect_status, f"case={case}: expected {expect_status}, got {res}"
        if expect_status == "published":
            assert "post_click" in site.event_names()
            if has_toggle:
                assert "copyright_toggle" in site.event_names(), "WU3: TikTok copyright check toggle was not enabled"
        else:
            assert "post_click" not in site.event_names(), f"WU3 violated ({case}): Post clicked despite refusal"
            expected_const = getattr(tk, expect_prefix)
            assert expected_const in (res.error or ""), f"case={case}: expected {expected_const!r} in {res.error!r}"
            # Run warmup.after_failed just like loop.post_stage does
            pid_row = env.conn.execute("SELECT id FROM posts WHERE clip_id=?", (cid,)).fetchone()
            env.warmup.after_failed(env.conn, env.cfg, "tt_cp", cid, pid_row[0] if pid_row else 0, res.error or "", env.clock.now())

            clip_status = env.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
            if expect_excluded:
                assert clip_status == "excluded", f"case={case}: expected clip excluded, got {clip_status}"
            else:
                assert clip_status != "excluded", f"case={case}: transient slow check must not exclude clip"

            # Check whether warm-ups on account are stopped
            still_blocked = env.warmup.not_due(env.conn, env.cfg, env.cfg.accounts[0], env.clock.now())
            if expect_stopped:
                assert still_blocked is not None, f"case={case}: expected warm-ups stopped on account after claim/strike"
            if expect_notice:
                ny = env.home / "logs" / "needs-you.md"
                assert ny.exists() and ny.read_text(encoding="utf-8").strip(), f"case={case}: expected owner notice"
    finally:
        env.conn.close()


@pytest.mark.parametrize(
    "case,banner,commercial_music,expect_status,expect_prefix,expect_excluded,expect_stopped,expect_notice",
    [
        ("clean", "No copyright issues found", None, "published", "", False, False, False),
        ("claim", "Your video may contain copyrighted audio", False, "failed_safe", "REFUSED_COPYRIGHT", True, True, False),
        ("strike", "Copyright strike: this audio is blocked", False, "failed_safe", "REFUSED_COPYRIGHT", True, True, False),
        ("unknown", "Unrecognized rights notice code 55", False, "failed_safe", "REFUSED_CHECKS", True, False, True),
        ("absent_without_no_music", "", None, "failed_safe", "REFUSED_NO_CHECK", True, False, True),
        ("absent_with_no_music", "", False, "published", "", False, False, False),
        ("unavailable_without_no_music", "Copyright check unavailable", None, "failed_safe", "REFUSED_NO_CHECK", True, False, True),
    ],
)
def test_wu3_instagram_real_browser_copyright_outcomes_and_db_reactions(
    tmp_path,
    monkeypatch,
    case,
    banner,
    commercial_music,
    expect_status,
    expect_prefix,
    expect_excluded,
    expect_stopped,
    expect_notice,
):
    """WU3: Real headless Chrome Instagram upload tests pre-publish copyright notices and no-commercial-music fallback."""
    _fast_browser(monkeypatch)
    from autoclip.post import instagram as ig

    env = _make_home(tmp_path, monkeypatch, [_acct("ig_cp", "instagram", handle="ig_wu_acct")])
    try:
        monkeypatch.setattr(env.post, "public_check", lambda url: True)
        cid, path = _seed_warmup(
            env,
            tmp_path,
            f"ig_{case}",
            "ig_cp",
            "instagram",
            commercial_music=commercial_music,
        )
        site = LocalInstagramCopyrightSite(handle="ig_wu_acct", copyright_banner=banner)

        with patched_browser(monkeypatch, site):
            res = _call_post(env, "instagram", "ig_cp", cid, path, f"Warmup reel {case}", ["#story"])

        assert res.status == expect_status, f"case={case}: expected {expect_status}, got {res}"
        if expect_status == "published":
            assert "share_click" in site.event_names()
        else:
            assert "share_click" not in site.event_names(), f"WU3 violated ({case}): Share clicked despite refusal"
            expected_const = getattr(ig, expect_prefix)
            assert expected_const in (res.error or ""), f"case={case}: expected {expected_const!r} in {res.error!r}"
            pid_row = env.conn.execute("SELECT id FROM posts WHERE clip_id=?", (cid,)).fetchone()
            env.warmup.after_failed(env.conn, env.cfg, "ig_cp", cid, pid_row[0] if pid_row else 0, res.error or "", env.clock.now())

            clip_status = env.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
            if expect_excluded:
                assert clip_status == "excluded", f"case={case}: expected clip excluded, got {clip_status}"
            if expect_stopped:
                assert env.warmup.not_due(env.conn, env.cfg, env.cfg.accounts[0], env.clock.now()) is not None
            if expect_notice:
                ny = env.home / "logs" / "needs-you.md"
                assert ny.exists() and ny.read_text(encoding="utf-8").strip(), f"case={case}: expected owner notice"
    finally:
        env.conn.close()


@pytest.mark.parametrize(
    "label,kw,yt_meta,expect_clear",
    [
        ("strict_commercial_music_false", dict(commercial_music=False), None, True),
        ("strict_no_commercial_music_true", dict(commercial_music=None, no_commercial_music=True), None, True),
        ("omitted_flag", dict(commercial_music=None), None, False),
        ("commercial_music_true", dict(commercial_music=True), None, False),
        ("commercial_music_string_false", dict(commercial_music="false"), None, False),
        ("commercial_music_int_zero", dict(commercial_music=0), None, False),
        ("conflicting_flags", dict(commercial_music=False, no_commercial_music=False), None, False),
        ("clip_mode_music", dict(commercial_music=False, extra_clip_json={"mode": "music"}), None, False),
        ("clip_is_music_clip", dict(commercial_music=False, extra_clip_json={"is_music_clip": True}), None, False),
        ("clip_track_label", dict(commercial_music=False, extra_clip_json={"track_label": "Song X"}), None, False),
        ("clip_has_music", dict(commercial_music=False, extra_clip_json={"has_music": True}), None, False),
        ("clip_bg_music", dict(commercial_music=False, extra_clip_json={"bg_music": "beat.mp3"}), None, False),
        ("evidence_music_layer", dict(commercial_music=False, evidence_json={"layers": [{"role": "music"}]}), None, False),
        ("evidence_bg_music_layer", dict(commercial_music=False, evidence_json={"layers": [{"role": "bg_music"}]}), None, False),
        ("evidence_track_card_layer", dict(commercial_music=False, evidence_json={"layers": [{"role": "track_card"}]}), None, False),
        ("evidence_soundtrack_layer", dict(commercial_music=False, evidence_json={"layers": [{"role": "soundtrack"}]}), None, False),
        ("evidence_has_music_true", dict(commercial_music=False, evidence_json={"has_music": True}), None, False),
        ("evidence_corrupt_json", dict(commercial_music=False, corrupt_evidence=True), None, False),
        ("evidence_clean_talk_layer", dict(commercial_music=False, evidence_json={"layers": [{"role": "hook_overlay"}]}), None, True),
        ("source_meta_track", dict(commercial_music=False), {"channel": "Host", "track": "Pop Hit"}, False),
        ("source_meta_artist", dict(commercial_music=False), {"channel": "Host", "artist": "Famous Singer"}, False),
        ("source_meta_album", dict(commercial_music=False), {"channel": "Host", "album": "LP 1"}, False),
        ("source_meta_music_category", dict(commercial_music=False), {"channel": "Host", "categories": ["Music"]}, False),
    ],
)
def test_wu3_no_commercial_music_fallback_strict_matrix(tmp_path, monkeypatch, label, kw, yt_meta, expect_clear):
    """WU3: fallback_copyright_problem strictly enforces boolean commercial_music=false / no_commercial_music=true,
    clean clip & evidence.json metadata, and clean source metadata from note_channel."""
    src_url = video_url(f"mx{label[:8]}")
    yt_map = {src_url: yt_meta} if yt_meta is not None else {src_url: {"channel": "Talk Show", "categories": ["Education"]}}
    env = _make_home(tmp_path, monkeypatch, [_acct("ig_mx", "instagram")], yt_dlp_info=yt_map)
    try:
        env.warmup.note_channel(env.conn, src_url)
        cid, _path = _seed_warmup(env, tmp_path, f"mx_{label}", "ig_mx", "instagram", url=src_url, **kw)
        problem = env.warmup.fallback_copyright_problem(env.conn, env.cfg, cid)
        if expect_clear:
            assert problem is None, f"{label}: expected cleared, got problem {problem!r}"
        else:
            assert problem is not None, f"{label}: expected refusal, got None"
    finally:
        env.conn.close()


@seed(SEED)
@settings(
    max_examples=24,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(["tiktok", "instagram"]),
    outcome=st.sampled_from(["clean", "claim", "strike", "checking", "unavailable", "absent", "unknown"]),
    cm_flag=st.sampled_from([None, True, False, "false"]),
    evidence_state=st.sampled_from(["clean", "music_layer", "corrupt"]),
    source_music=st.booleans(),
)
def test_wu3_property_copyright_outcomes_and_music_fallback(
    monkeypatch, platform, outcome, cm_flag, evidence_state, source_music
):
    """WU3 property: for any combination of platform, copyright check outcome, commercial_music flag,
    evidence state, and source music metadata, fallback clearance and classifier obey WU3."""
    from autoclip.post import instagram as ig, tiktok as tk

    samples = {
        "clean": "No copyright issues found",
        "claim": "Audio muted due to copyright claim",
        "strike": "Copyright strike detected",
        "checking": "Checking copyright...",
        "unavailable": "Copyright check unavailable",
        "absent": "",
        "unknown": "Unrecognized rights state xyz",
    }
    classifier = tk.copyright_result if platform == "tiktok" else ig.copyright_result
    assert classifier(samples[outcome]) == outcome

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        src_url = video_url("wu3prop0001")
        meta = {"channel": "Talks", "track": "Chart Hit"} if source_music else {"channel": "Talks", "categories": ["People & Blogs"]}
        env = _make_home(td_path, monkeypatch, [_acct("wu3_a", platform)], yt_dlp_info={src_url: meta})
        try:
            env.warmup.note_channel(env.conn, src_url)
            ev_kw: dict[str, Any] = {}
            if evidence_state == "clean":
                ev_kw["evidence_json"] = {"layers": [{"role": "caption"}]}
            elif evidence_state == "music_layer":
                ev_kw["evidence_json"] = {"layers": [{"role": "bg_music"}]}
            else:
                ev_kw["corrupt_evidence"] = True

            cid, _p = _seed_warmup(
                env, td_path, "wu3c", "wu3_a", platform, url=src_url, commercial_music=cm_flag, **ev_kw
            )
            prob = env.warmup.fallback_copyright_problem(env.conn, env.cfg, cid)
            expected_clear = (cm_flag is False) and (evidence_state == "clean") and (not source_music)
            if expected_clear:
                assert prob is None, f"expected fallback cleared, got {prob!r}"
            else:
                assert prob is not None, f"expected fallback refused for cm={cm_flag!r}, ev={evidence_state}, src_music={source_music}"
        finally:
            env.conn.close()


# ==============================================================================
# WU6: No paid label on a warm-up; always a paid label on a paid clip
# ==============================================================================


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu6_warmup_never_gets_paid_label_even_when_caller_passes_paid_true(tmp_path, monkeypatch, platform):
    """WU6: post.post forces paid=False/is_paid=False for warm-ups on every platform even if caller passes
    paid_content=True and disclosure='branded_content'."""
    aid = f"{platform[:2]}_nopaid"
    env = _make_home(tmp_path, monkeypatch, [_acct(aid, platform)])
    try:
        calls = _install_stub_uploaders(monkeypatch, env)
        cid, path = _seed_warmup(env, tmp_path, f"wu6_{platform}", aid, platform, commercial_music=False)

        res = _call_post(
            env, platform, aid, cid, path, "Pure organic warm-up clip", ["#story"],
            paid_content=True, disclosure="branded_content",
        )
        assert res.status == "published", res
        assert len(calls) == 1
        assert calls[0]["paid"] is False, f"WU6 violated: warm-up handed with paid=True on {platform}"
        lower_cap = calls[0]["caption"].casefold()
        for tag in DISCLOSURE_TAGS:
            assert tag not in lower_cap, f"WU6 violated: paid tag {tag} found in warm-up caption on {platform}: {calls[0]['caption']}"
    finally:
        env.conn.close()


def test_wu6_tiktok_real_browser_warmup_turns_off_preenabled_disclosure_and_paid_clip_turns_it_on(tmp_path, monkeypatch):
    """WU6 real-browser contrast on TikTok:
    1. Warm-up turns OFF a pre-enabled Content Disclosure switch even if caller passed paid_content=True.
    2. Paid clip turns ON Content Disclosure and selects Branded content, and includes a disclosure tag."""
    _fast_browser(monkeypatch)
    from autoclip.post import tiktok as tk
    orig_u = tk.upload_video
    monkeypatch.setattr(tk, "upload_video", lambda *a, **kw: orig_u(*a, **{**kw, "upload_timeout_s": 12.0}))
    env = _make_home(tmp_path, monkeypatch, [_acct("tt_wu6", "tiktok", handle="tt_wu_acct")])
    try:
        monkeypatch.setattr(env.post, "public_check", lambda url: True)

        # 1. Warm-up clip with Content Disclosure pre-enabled on page
        w_cid, w_path = _seed_warmup(env, tmp_path, "wu6_w", "tt_wu6", "tiktok", commercial_music=False)
        site_w = LocalTikTokCopyrightSite(
            handle="tt_wu_acct",
            has_copyright_toggle=True,
            after_toggle_text="No issues found",
            initial_disclosure_on=True,
        )
        with patched_browser(monkeypatch, site_w):
            res_w = _call_post(
                env, "tiktok", "tt_wu6", w_cid, w_path, "Organic warm-up story", ["#story"],
                paid_content=True, disclosure="branded_content",
            )
        assert res_w.status == "published", res_w
        assert site_w.last_post_state.get("disclosure_on") is False, f"WU6 violated on TikTok warm-up: {site_w.last_post_state}"
        assert site_w.last_post_state.get("branded_content") is False
        assert not any(t in site_w.last_post_state.get("caption", "").casefold() for t in DISCLOSURE_TAGS)

        # 2. Paid clip MUST turn ON Content Disclosure + Branded content AND include disclosure tag
        p_cid, p_path = _seed_paid(env, tmp_path, "wu6_p", "tiktok")
        site_p = LocalTikTokCopyrightSite(
            handle="tt_wu_acct",
            has_copyright_toggle=False,
            initial_disclosure_on=False,
            video_id="7411888877776666999",
        )
        with patched_browser(monkeypatch, site_p):
            res_p = _call_post(
                env, "tiktok", "tt_wu6", p_cid, p_path, "Paid campaign story", ["#podcast"],
                paid_content=True, disclosure="branded_content",
            )
        assert res_p.status == "published", res_p
        assert site_p.last_post_state.get("disclosure_on") is True, f"Paid TikTok clip missing disclosure switch: {site_p.last_post_state}"
        assert site_p.last_post_state.get("branded_content") is True
        assert any(t in site_p.last_post_state.get("caption", "").casefold() for t in DISCLOSURE_TAGS)
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("where", ["caption", "title", "hashtags"])
@pytest.mark.parametrize("tag", ["#ad", "#Sponsored", "#ADVERTISEMENT"])
def test_wu6_warmup_with_disclosure_tag_refused_at_all_three_gates(tmp_path, monkeypatch, platform, where, tag):
    """WU6: A warm-up carrying #ad, #sponsored, or #advertisement in caption, title, or hashtags is refused
    by warmup.ready, loop.last_check, and post.post."""
    aid = f"{platform[:2]}_tag"
    env = _make_home(tmp_path, monkeypatch, [_acct(aid, platform)])
    try:
        calls = _install_stub_uploaders(monkeypatch, env)
        cap = f"Organic clip {tag}" if where == "caption" else "Organic clip"
        title = f"Title {tag}" if where == "title" else "Clean title"
        tags = ["#podcast", tag] if where == "hashtags" else ["#podcast"]
        cid, path = _seed_warmup(
            env, tmp_path, f"wu6tag_{where}", aid, platform, caption=cap, title=title, hashtags=tags, commercial_music=False
        )
        acct = env.cfg.accounts[0]

        assert cid not in [c.id for c, _camp in env.warmup.ready(env.conn, env.cfg, acct)[0]]
        assert _last_check_errors(env, acct, cid, caption=cap, tags=tags, title=title)
        res = _call_post(env, platform, aid, cid, path, cap, tags)
        assert res.status == "failed_safe", f"WU6 violated: warm-up with {tag} in {where} was not refused on {platform}: {res}"
        assert "AttributeError" not in (res.error or "") and "TypeError" not in (res.error or ""), f"unexpected crash instead of WU6 refusal: {res}"
        assert calls == []
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu6_paid_clip_always_gets_paid_label_on_every_platform(tmp_path, monkeypatch, platform):
    """WU6 contrast: a paid campaign clip ALWAYS carries a paid disclosure label on YouTube, TikTok, and Instagram."""
    aid = f"{platform[:2]}_paid"
    env = _make_home(tmp_path, monkeypatch, [_acct(aid, platform)])
    try:
        calls = _install_stub_uploaders(monkeypatch, env)
        cid, path = _seed_paid(env, tmp_path, f"paid_{platform}", platform)

        res = _call_post(env, platform, aid, cid, path, "Campaign podcast clip", ["#podcast"])
        assert res.status == "published", res
        assert len(calls) == 1
        handed = calls[0]["caption"].casefold()
        assert any(t in handed for t in DISCLOSURE_TAGS), f"Paid clip on {platform} missing disclosure tag: {calls[0]}"
        if platform in ("youtube", "tiktok"):
            assert calls[0]["paid"] is True, f"Paid clip on {platform} missing platform paid flag: {calls[0]}"
    finally:
        env.conn.close()


@seed(SEED)
@settings(
    max_examples=24,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    is_warmup=st.booleans(),
    caller_paid=st.sampled_from([None, False, True]),
    injected_tag=st.sampled_from(["", "#ad", "#Ad", "#sponsored", "#ADVERTISEMENT"]),
)
def test_wu6_property_warmup_never_labeled_paid_and_paid_always_labeled(
    monkeypatch, platform, is_warmup, caller_paid, injected_tag
):
    """WU6 property: warm-ups never receive a paid label and any warm-up containing a disclosure tag is refused;
    paid clips always receive a paid disclosure label."""
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        aid = "wu6_p"
        env = _make_home(td_path, monkeypatch, [_acct(aid, platform)])
        try:
            calls = _install_stub_uploaders(monkeypatch, env)
            cap = f"Story clip {injected_tag}".strip()
            if is_warmup:
                cid, path = _seed_warmup(env, td_path, "c_wu6", aid, platform, caption=cap, commercial_music=False)
            else:
                cid, path = _seed_paid(env, td_path, "c_wu6", platform)

            res = _call_post(env, platform, aid, cid, path, cap, ["#podcast"], paid_content=caller_paid)

            if is_warmup and injected_tag:
                assert res.status == "failed_safe"
                assert calls == []
            elif is_warmup:
                assert res.status == "published"
                assert len(calls) == 1
                assert calls[0]["paid"] is False
                assert not any(t in calls[0]["caption"].casefold() for t in DISCLOSURE_TAGS)
            else:
                assert res.status == "published"
                assert len(calls) == 1
                assert any(t in calls[0]["caption"].casefold() for t in DISCLOSURE_TAGS)
                if platform in ("youtube", "tiktok"):
                    assert calls[0]["paid"] is True
        finally:
            env.conn.close()
