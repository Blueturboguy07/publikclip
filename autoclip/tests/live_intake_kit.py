"""Shared harness for live campaign intake tests (LI1 to LI5).

Uses a real local HTTP server serving Next.js RSC pages shaped like Content Rewards
campaign pages, the real campaignstatus.read_public, the real loop.post_stage and
post.post, and stand-in social uploaders that record the exact moment of the
irreversible publish click.
"""
from __future__ import annotations

import dataclasses
import json
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from autoclip import campaignstatus as cs
from autoclip import loop, post as postmod
from autoclip.post import browser as browsermod
from autoclip.post import instagram as igmod
from autoclip.post import tiktok as ttmod
from autoclip.post import youtube as ytmod
from autoclip.scout.http import PoliteClient
from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import pick_campaign, seed_ready_clip
from selfimprovekit import all_log_text, needs_you_text

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 14, 0, 0, tzinfo=UTC)
FAR_END = "2027-06-01T00:00:00+00:00"
PODCASTS = "podcasts"

CID_A = "11111111-1111-4111-8111-111111111111"
CID_B = "22222222-2222-4222-8222-222222222222"
CID_C = "33333333-3333-4333-8333-333333333333"
CID_OTHER_PAGE = "99999999-9999-4999-8999-999999999999"

YT_CHANNEL = "UCtestLiveIntake0000001A"
IG_HANDLE = "ig_live_intake_1"
TT_HANDLE = "tt_live_intake_1"


def render_cr_page(
    cid: str,
    *,
    data_status: str | None = "active",
    status_line: str | None = "Accepting submissions",
    title: str = "Live Intake Campaign",
    brief_html: str = "",
    requires_draft: bool = False,
    status_prefix: str = "Status: ",
    extra_config: dict[str, Any] | None = None,
) -> str:
    """Render a Content Rewards detail page with real Next.js RSC flight data."""
    cfg: dict[str, Any] = {
        "payoutModel": [{"platform": "INSTAGRAM", "minPayout": 500}],
    }
    if requires_draft:
        cfg["requiresDraftApproval"] = True
        cfg["draftApprovalRequired"] = True
    if extra_config:
        cfg.update(extra_config)

    data: dict[str, Any] = {
        "id": cid,
        "title": title,
        "kind": "clipping",
        "configuration": cfg,
    }
    if data_status is not None:
        data["status"] = data_status

    query = {
        "dehydratedAt": 1766836800000,
        "queryKey": ["campaigns", "detail", cid],
        "state": {"data": data},
    }
    payload = "1a:" + json.dumps(query) + "\n"
    status_block = f"<p>{status_prefix}{status_line}</p>" if status_line is not None else ""
    return (
        "<!DOCTYPE html><html><head><title>" + title + "</title></head><body>"
        f"<main><h1>{title}</h1>{status_block}"
        f"<section class='brief'>{brief_html}</section></main>"
        f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
        "</body></html>"
    )


def render_signin_page() -> str:
    """Render a sign-in response with no campaign details."""
    return (
        "<!DOCTYPE html><html><head><title>Sign in - Content Rewards</title></head>"
        "<body><main><h1>Sign in to Content Rewards</h1>"
        "<form action='/login'><input name='email' type='email'>"
        "<button type='submit'>Continue</button></form></main></body></html>"
    )


@dataclasses.dataclass
class ServerHit:
    cid: str
    path: str
    clock_ts: datetime
    wall_mono: float
    mode: str


class CampaignPageServer:
    """Local HTTP server on 127.0.0.1 serving Content Rewards campaign pages."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._routes: dict[str, dict[str, Any]] = {}
        self.hits: list[ServerHit] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def url(self, cid: str) -> str:
        return f"http://127.0.0.1:{self.port}/c/{cid}"

    def set_open(
        self,
        cid: str,
        *,
        title: str = "Open Campaign",
        status_line: str = "Accepting submissions",
        brief_html: str = "",
        requires_draft: bool = False,
    ) -> None:
        html = render_cr_page(
            cid,
            data_status="active",
            status_line=status_line,
            title=title,
            brief_html=brief_html,
            requires_draft=requires_draft,
        )
        with self._lock:
            self._routes[cid] = {"mode": "html", "code": 200, "body": html}

    def set_closed(
        self,
        cid: str,
        *,
        data_status: str = "paused",
        status_line: str = "Not accepting submissions",
        title: str = "Closed Campaign",
    ) -> None:
        html = render_cr_page(
            cid,
            data_status=data_status,
            status_line=status_line,
            title=title,
        )
        with self._lock:
            self._routes[cid] = {"mode": "html", "code": 200, "body": html}

    def set_http_error(self, cid: str, code: int = 503, body: str = "Service Unavailable") -> None:
        with self._lock:
            self._routes[cid] = {"mode": f"http_{code}", "code": code, "body": body}

    def set_drop(self, cid: str) -> None:
        with self._lock:
            self._routes[cid] = {"mode": "drop"}

    def set_slow(self, cid: str, delay_s: float) -> None:
        html = render_cr_page(cid, data_status="active", status_line="Accepting submissions")
        with self._lock:
            self._routes[cid] = {"mode": "slow", "delay_s": delay_s, "code": 200, "body": html}

    def set_signin(self, cid: str, *, redirect: bool = False) -> None:
        with self._lock:
            if redirect:
                self._routes[cid] = {"mode": "redirect_signin", "code": 302, "location": "/signin"}
            else:
                self._routes[cid] = {"mode": "signin", "code": 200, "body": render_signin_page()}

    def set_wrong_campaign(self, cid: str, other_cid: str = CID_OTHER_PAGE) -> None:
        html = render_cr_page(
            other_cid,
            data_status="active",
            status_line="Accepting submissions",
            title="Different Campaign",
        )
        with self._lock:
            self._routes[cid] = {"mode": "wrong_campaign", "code": 200, "body": html}

    def set_unknown_status(
        self,
        cid: str,
        *,
        data_status: str | None = "mysterious_state",
        status_line: str | None = "Awaiting carrier pigeon",
    ) -> None:
        html = render_cr_page(
            cid,
            data_status=data_status,
            status_line=status_line,
            title="Mystery Campaign",
        )
        with self._lock:
            self._routes[cid] = {"mode": "unknown_status", "code": 200, "body": html}

    def hits_for(self, cid: str) -> list[ServerHit]:
        with self._lock:
            return [h for h in self.hits if h.cid == cid]

    def start(self) -> "CampaignPageServer":
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/signin":
                    body = render_signin_page().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                cid = self.path.rsplit("/", 1)[-1].split("?", 1)[0]
                with server_ref._lock:
                    spec = dict(server_ref._routes.get(cid, {"mode": "html", "code": 200, "body": render_cr_page(cid)}))
                    server_ref.hits.append(
                        ServerHit(
                            cid=cid,
                            path=self.path,
                            clock_ts=server_ref.clock.now(),
                            wall_mono=time.monotonic(),
                            mode=spec["mode"],
                        )
                    )

                mode = spec["mode"]
                if mode == "drop":
                    self.connection.close()
                    return
                if mode == "redirect_signin":
                    self.send_response(302)
                    self.send_header("Location", spec["location"])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode == "slow":
                    time.sleep(float(spec["delay_s"]))

                body = spec["body"].encode("utf-8")
                self.send_response(int(spec["code"]))
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class RecordingPoliteClient(PoliteClient):
    """Real PoliteClient over local HTTP that routes contentrewards.com to the local test server."""

    def __init__(self, server_port: int | None = None, **kwargs: Any) -> None:
        super().__init__(min_interval_s=0.0, sleep=lambda _: None, **kwargs)
        self.server_port = server_port
        self.requests: list[dict[str, Any]] = []

    def get_text(self, url: str, *, retries: int | None = None, timeout: float | None = None) -> str:
        self.requests.append({"url": url, "retries": retries, "timeout": timeout})
        target = url
        if self.server_port is not None:
            for prefix in ("https://www.contentrewards.com", "https://contentrewards.com", "http://www.contentrewards.com", "http://contentrewards.com"):
                if target.startswith(prefix):
                    target = f"http://127.0.0.1:{self.server_port}" + target[len(prefix):]
                    break
        return super().get_text(target, retries=retries, timeout=timeout)


def _is_loopback_host(host: Any) -> bool:
    return str(host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


def install_loopback_only_guards(monkeypatch) -> dict[str, list[str]]:
    """Allow sockets ONLY to 127.0.0.1/localhost/::1 and block all external hosts and subprocesses."""
    real_connect = socket.socket.connect
    real_create = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo
    blocked: dict[str, list[str]] = {"net": [], "proc": []}

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if _is_loopback_host(host):
            return real_connect(self, address)
        blocked["net"].append(repr(address)[:120])
        raise OSError(f"external network blocked: {address!r}")

    def guarded_create(address, *a, **k):
        host = address[0] if isinstance(address, tuple) and address else address
        if _is_loopback_host(host):
            return real_create(address, *a, **k)
        blocked["net"].append(repr(address)[:120])
        raise OSError(f"external network blocked: {address!r}")

    def guarded_getaddrinfo(host, *a, **k):
        if _is_loopback_host(host):
            return real_getaddrinfo(host, *a, **k)
        blocked["net"].append(repr(host)[:120])
        raise OSError(f"external DNS blocked: {host!r}")

    def blocked_proc(*a, **k):
        blocked["proc"].append(repr(a)[:120])
        raise OSError("subprocess blocked")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    for fn in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, fn, blocked_proc)
    return blocked


@dataclasses.dataclass
class PublishClick:
    platform: str
    ts: datetime
    video: str
    post_url: str
    post_id: str


class LiveIntakeWorld:
    """Real loop.post_stage + real post.post + real campaignstatus.read_public + local HTTP server.

    Only the social uploader (upload_reel / upload_short / upload_video) and its browser profile
    open + public_check are replaced. The stand-in uploader invokes mark_unknown() right before
    recording the exact publish-click timestamp on the movable FakeClock.
    """

    def __init__(
        self,
        env,
        tmp_path: Path,
        server: CampaignPageServer,
        clock: FakeClock,
        client: RecordingPoliteClient,
        monkeypatch,
    ) -> None:
        self.env = env
        self.tmp = tmp_path
        self.server = server
        self.clock = clock
        self.client = client
        self.upload_duration_s: float = 0.0
        self.before_publish_hook: Callable[[], None] | None = None
        self.publish_clicks: list[PublishClick] = []
        self.upload_entries: list[dict[str, Any]] = []
        self._seq = 0

        @contextmanager
        def fake_open_profile(_profile_dir, **_kw):
            yield object(), object()

        def make_uploader(platform: str):
            def _upload(*_args, mark_unknown: Callable[[], None] | None = None, **kwargs):
                video = str(kwargs.get("video") or kwargs.get("video_path") or "")
                self.upload_entries.append({"platform": platform, "ts": self.clock.now(), "video": video})
                if self.upload_duration_s:
                    self.clock.advance(timedelta(seconds=self.upload_duration_s))
                if self.before_publish_hook is not None:
                    hook = self.before_publish_hook
                    self.before_publish_hook = None
                    hook()
                if mark_unknown is not None:
                    mark_unknown()
                click_ts = self.clock.now()
                self._seq += 1
                pid = f"LIVE{self._seq:04d}"
                if platform == "instagram":
                    url = f"https://www.instagram.com/reel/{pid}/"
                elif platform == "youtube":
                    url = f"https://www.youtube.com/shorts/{pid}"
                else:
                    url = f"https://www.tiktok.com/@{TT_HANDLE}/video/{pid}"
                self.publish_clicks.append(
                    PublishClick(platform=platform, ts=click_ts, video=video, post_url=url, post_id=pid)
                )
                return browsermod.Outcome(post_url=url, post_id=pid, notes=[])

            return _upload

        self._monkeypatch = monkeypatch
        self._fake_open_profile = fake_open_profile
        monkeypatch.setattr(igmod, "upload_reel", make_uploader("instagram"))
        monkeypatch.setattr(ytmod, "upload_short", make_uploader("youtube"))
        monkeypatch.setattr(ttmod, "upload_video", make_uploader("tiktok"))
        monkeypatch.setattr(postmod, "public_check", lambda *_a, **_k: True)
        monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, "ok"))
        monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)

    def campaign(
        self,
        cid: str,
        title: str,
        score: float,
        *,
        status: str = "joined",
        source: str = "contentrewards",
        platforms: list[str] | None = None,
        ends_at: str = FAR_END,
        url: str | None = None,
        **over,
    ):
        plats = platforms or ["instagram", "youtube", "tiktok"]
        cpm = {p: 3.0 for p in plats}
        c = make_campaign(
            id=cid,
            source=source,
            url=url or self.server.url(cid),
            title=title,
            platforms=plats,
            cpm_by_platform=cpm,
            score=float(score),
            ends_at=ends_at,
            **over,
        )
        pick_campaign(self.env, c, status=status)
        self.env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        self.env.conn.commit()
        return c

    def clip(self, cid: str, name: str, *, score: float = 80.0, platform: str = "instagram") -> str:
        path = self.tmp / f"{cid}-{name}-{platform}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + f"{cid}-{name}-{platform}".encode() + b"\x00" * 2048)
        clip_id = seed_ready_clip(self.env, campaign_id=cid, path=path, platform=platform)
        payload = json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
        payload.update(score=float(score), phash=f"ph-{cid}-{name}-{platform}")
        self.env.conn.execute(
            "UPDATE clips SET json=?, score=? WHERE id=?",
            (json.dumps(payload), float(score), clip_id),
        )
        self.env.conn.commit()
        return str(clip_id)

    def store_reading(
        self,
        cid: str,
        accepting: bool,
        age_seconds: float,
        *,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> None:
        base = now or self.clock.now()
        text = reason or ("Accepting submissions" if accepting else "Not accepting submissions")
        cs.record(
            self.env.conn,
            cid,
            cs.Reading(accepting=accepting, reason=text, ts=base - timedelta(seconds=age_seconds)),
        )

    def post_stage(self, account: str = "ig1", *, dry_run: bool = False) -> dict[str, Any]:
        with cs.use_client(self.client):
            out = loop.post_stage(
                self.env.conn,
                self.env.cfg,
                now=self.clock.now(),
                account_id=account,
                dry_run=dry_run,
            )
        assert out, f"post_stage returned empty list for {account}"
        return out[0]

    def posted_campaigns(self) -> list[str]:
        return [
            r[0]
            for r in self.env.rows(
                "SELECT c.campaign_id FROM posts p JOIN clips c ON c.id = p.clip_id "
                "WHERE p.status IN ('published', 'unknown', 'lost') ORDER BY p.id"
            )
        ]

    def all_post_rows(self) -> list[tuple]:
        return self.env.rows(
            "SELECT id, clip_id, account_id, platform, status, post_url, posted_at, error FROM posts ORDER BY id"
        )

    def clip_status(self, clip_id: str) -> str:
        return self.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def failure_snapshot(self) -> dict[str, Any]:
        kv = self.env.rows(
            "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' "
            "OR key LIKE 'cooldown:%' OR key LIKE 'post_attempts:%' "
            "OR key LIKE 'fail:%' ORDER BY key"
        )
        return {
            "kv": kv,
            "fix_signatures": self.env.rows("SELECT sig FROM fix_signatures"),
            "account_events": self.env.rows(
                "SELECT account_id, kind, detail FROM account_events ORDER BY ts, kind"
            ),
        }

    def notices(self) -> list[str]:
        return [ln for ln in needs_you_text(self.env.cfg).splitlines() if ln.lstrip().startswith("- ")]

    def log_text(self) -> str:
        return all_log_text(self.env.cfg)

    def log_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.env.cfg.logs_dir.exists():
            for p in sorted(self.env.cfg.logs_dir.glob("*.jsonl")):
                for line in p.read_text(encoding="utf-8").splitlines():
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        return out
