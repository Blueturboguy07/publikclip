"""Local YouTube Studio HTTP server and real headless Chromium bridge for DL3/DL4/DL5 tests.

The authoritative state for every video lives on the local HTTP server (title, description,
paid_promotion flag, video_blob_sha256, deleted flag, save_count). Tests assert on the server's
state and database/CLI outcomes rather than internal mock call logs.
"""
from __future__ import annotations

import hashlib
import html
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from realbrowser import patched_browser

EXPECTED_CHANNEL = "UCexpected1234567890"
OTHER_CHANNEL = "UCotherchan987654321"
ALLOWED_HOSTS = {"studio.youtube.com", "www.youtube.com", "youtube.com", "youtu.be", "accounts.google.com"}


_READ_EDITABLE_JS = r"""
function readEditable(root) {
  const BLOCKS = new Set(['DIV', 'P', 'LI', 'SECTION', 'ARTICLE', 'HEADER', 'FOOTER', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
  const lines = [];
  let cur = '';
  let hasInline = false;

  function flushLine() {
    lines.push(cur);
    cur = '';
    hasInline = false;
  }

  function walk(node, inBlock) {
    if (node.nodeType === Node.TEXT_NODE) {
      const parts = (node.nodeValue || '').replace(/\r\n?/g, '\n').split('\n');
      for (let i = 0; i < parts.length; i++) {
        if (i > 0) flushLine();
        cur += parts[i];
        hasInline = true;
      }
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = node.tagName;
    if (tag === 'BR') {
      if (inBlock && !node.nextSibling) return;
      flushLine();
      return;
    }
    if (BLOCKS.has(tag)) {
      if (hasInline) flushLine();
      for (const child of node.childNodes) walk(child, true);
      flushLine();
      return;
    }
    for (const child of node.childNodes) walk(child, inBlock);
  }

  for (const child of root.childNodes) walk(child, false);
  if (hasInline || lines.length === 0) {
    lines.push(cur);
  } else if (root.lastChild && root.lastChild.nodeType === Node.ELEMENT_NODE && root.lastChild.tagName === 'BR') {
    lines.push('');
  }
  return lines.join('\n');
}
"""


def _js(value: Any) -> str:
    return json.dumps(value)


class LocalStudioServer:
    """In-process HTTP server mimicking YouTube Studio edit and upload endpoints."""

    def __init__(self, channel_id: str = EXPECTED_CHANNEL) -> None:
        self.lock = threading.Lock()
        self.active_channel_id = channel_id
        self.permission_denied = False
        self.login_mode: str | None = None  # None | "google" | "studio_dialog"
        self.upload_checkbox_mode = "behind_show_more"  # behind_show_more | visible | missing | doubled | already_on | flips_back
        self.videos: dict[str, dict[str, Any]] = {}
        self.uploaded_ids: list[str] = []
        self._next_upload_seq = 1

        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8",
                      headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                orig_host = (self.headers.get("X-Orig-Host") or "studio.youtube.com").lower()
                path = urlparse(self.path).path

                if orig_host == "accounts.google.com":
                    self._send(200, b"<!doctype html><html><head><title>Sign in</title></head>"
                                    b"<body><h1>Sign in to continue</h1></body></html>")
                    return

                if orig_host in {"www.youtube.com", "youtube.com"} and path == "/upload":
                    if server_ref.login_mode == "google":
                        self._send(200, b"<!doctype html><html><body><script>"
                                        b"window.location.replace('https://accounts.google.com/v3/signin');"
                                        b"</script></body></html>")
                        return
                    target = f"https://studio.youtube.com/channel/{server_ref.active_channel_id}/videos/upload"
                    self._send(200, f"<!doctype html><html><body><script>"
                                    f"window.location.replace({_js(target)});"
                                    f"</script></body></html>".encode("utf-8"))
                    return

                if orig_host in {"www.youtube.com", "youtube.com"} and path.startswith("/shorts/"):
                    vid = path.split("/shorts/", 1)[1].strip("/")
                    with server_ref.lock:
                        v = server_ref.videos.get(vid)
                    if not v or v["deleted"]:
                        self._send(404, b"<html><title>Video unavailable</title></html>")
                        return
                    title_h = html.escape(v["title"])
                    self._send(200, f"<!doctype html><html><head><title>{title_h}</title></head>"
                                    f"<body><h1>{title_h}</h1></body></html>".encode("utf-8"))
                    return

                if server_ref.login_mode == "google":
                    self._send(200, b"<!doctype html><html><body><script>"
                                    b"window.location.replace('https://accounts.google.com/v3/signin');"
                                    b"</script></body></html>")
                    return

                if server_ref.login_mode == "studio_dialog":
                    self._send(200, b"<!doctype html><html><head><title>Sign in to YouTube</title></head>"
                                    b"<body><div role='dialog'><h2>Sign in to continue</h2></div></body></html>")
                    return

                if path in ("", "/"):
                    target = f"https://studio.youtube.com/channel/{server_ref.active_channel_id}"
                    self._send(200, f"<!doctype html><html><body><script>"
                                    f"window.location.replace({_js(target)});"
                                    f"</script></body></html>".encode("utf-8"))
                    return

                if path.startswith("/channel/"):
                    if server_ref.permission_denied:
                        self._send(200, b"<!doctype html><html><head><title>Oops</title></head>"
                                        b"<body><p>Oops, you don't have permission to view this page</p></body></html>")
                        return
                    if path.endswith("/videos/upload"):
                        self._send(200, server_ref._render_upload_page().encode("utf-8"))
                        return
                    self._send(200, f"<!doctype html><html><head><title>Channel dashboard</title></head>"
                                    f"<body><ytcp-app><div id='channel'>{html.escape(path)}</div></ytcp-app>"
                                    f"</body></html>".encode("utf-8"))
                    return

                if path.startswith("/video/") and path.endswith("/edit"):
                    vid = path.split("/")[2]
                    with server_ref.lock:
                        v = server_ref.videos.get(vid)
                        snap = dict(v) if v else None
                    if snap is None or snap["deleted"] or snap["channel_id"] != server_ref.active_channel_id:
                        self._send(200, b"<!doctype html><html><head><title>Oops</title></head>"
                                        b"<body><p>Oops, you don't have permission to view this page</p></body></html>")
                        return
                    if snap.get("on_load_hook"):
                        snap["on_load_hook"](snap)
                    self._send(200, server_ref._render_edit_page(vid, snap).encode("utf-8"))
                    return

                self._send(404, b"not found", "text/plain")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8") or "{}")
                path = urlparse(self.path).path

                if path.startswith("/api/video/") and path.endswith("/save"):
                    vid = path.split("/")[3]
                    with server_ref.lock:
                        v = server_ref.videos.get(vid)
                        delay_ms = int(v.get("save_delay_ms", 0)) if v else 0
                        drop = bool(v.get("drop_save", False)) if v else False
                        server_flip_back = (v.get("checkbox_mode") == "server_flips_back") if v else False
                        on_save_hook = v.get("on_save_hook") if v else None
                    if delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
                    with server_ref.lock:
                        v = server_ref.videos.get(vid)
                        if v is None:
                            self._send(404, b"{}", "application/json")
                            return
                        if not drop:
                            v["save_count"] += 1
                            v["title"] = data["title"]
                            v["description"] = data["description"]
                            v["paid_promotion"] = False if server_flip_back else bool(data["paid_promotion"])
                            if on_save_hook:
                                on_save_hook(v)
                    self._send(200, json.dumps({"ok": True}).encode("utf-8"), "application/json")
                    return

                if path.startswith("/api/video/") and path.endswith("/delete"):
                    vid = path.split("/")[3]
                    with server_ref.lock:
                        if vid in server_ref.videos:
                            server_ref.videos[vid]["deleted"] = True
                    self._send(200, b'{"deleted":true}', "application/json")
                    return

                if path == "/api/upload/publish":
                    with server_ref.lock:
                        vid = f"UPVID{server_ref._next_upload_seq:06d}"
                        server_ref._next_upload_seq += 1
                        blob_hash = hashlib.sha256(f"uploaded:{vid}".encode("utf-8")).hexdigest()
                        server_ref.videos[vid] = {
                            "video_id": vid,
                            "channel_id": server_ref.active_channel_id,
                            "title": data["title"],
                            "description": data["description"],
                            "paid_promotion": bool(data["paid_promotion"]),
                            "video_blob_sha256": blob_hash,
                            "deleted": False,
                            "save_count": 1,
                        }
                        server_ref.uploaded_ids.append(vid)
                    self._send(200, json.dumps({"video_id": vid}).encode("utf-8"), "application/json")
                    return

                self._send(404, b"{}", "application/json")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def add_video(
        self,
        video_id: str,
        *,
        title: str,
        description: str,
        paid_promotion: bool = False,
        channel_id: str | None = None,
        save_delay_ms: int = 0,
        drop_save: bool = False,
        editor_trailing_spaces: bool = False,
        checkbox_mode: str = "behind_show_more",
        on_save_hook: Any = None,
    ) -> dict[str, Any]:
        blob_hash = hashlib.sha256(f"video-bytes:{video_id}".encode("utf-8")).hexdigest()
        rec = {
            "video_id": video_id,
            "channel_id": channel_id or self.active_channel_id,
            "title": title,
            "description": description,
            "paid_promotion": paid_promotion,
            "video_blob_sha256": blob_hash,
            "deleted": False,
            "save_count": 0,
            "save_delay_ms": save_delay_ms,
            "drop_save": drop_save,
            "editor_trailing_spaces": editor_trailing_spaces,
            "checkbox_mode": checkbox_mode,
            "on_save_hook": on_save_hook,
        }
        with self.lock:
            self.videos[video_id] = rec
        return rec

    def snapshot(self, video_id: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.videos[video_id])

    def _checkbox_html(self, checked: bool, mode: str) -> tuple[str, str]:
        aria = "true" if checked else "false"
        one = (
            f'<div id="paid-promotion-container">'
            f'<div id="paid-promotion-checkbox" role="checkbox" tabindex="0" aria-checked="{aria}" '
            f'aria-label="My video contains paid promotion like a product placement, sponsorship, or endorsement">'
            f'My video contains paid promotion</div></div>'
        )
        if mode == "missing":
            return "", ""
        if mode == "doubled":
            two = (
                one
                + f'<div id="paid-promotion-container-2">'
                + f'<div id="paid-promotion-checkbox-2" role="checkbox" tabindex="0" aria-checked="{aria}" '
                + f'aria-label="My video contains paid promotion like a product placement, sponsorship, or endorsement">'
                + f'My video contains paid promotion</div></div>'
            )
            return "", two
        if mode == "behind_show_more":
            btn = '<button id="toggle-button" type="button">Show more</button>'
            return btn, f'<div id="more-section" style="display:none">{one}</div>'
        return "", one

    def _render_edit_page(self, vid: str, v: dict[str, Any]) -> str:
        mode = v.get("checkbox_mode", "behind_show_more")
        checked = bool(v["paid_promotion"])
        pad = "   " if v.get("editor_trailing_spaces") else ""
        shown_title = v["title"] + pad
        shown_desc = "\n".join(line + pad for line in v["description"].split("\n"))
        toggle_btn, box_html = self._checkbox_html(checked, mode)
        flips_client = mode == "flips_back"
        return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Video details - YouTube Studio</title></head>
<body>
<ytcp-app>
  <div id="title-textarea">
    <div id="textbox" contenteditable="true" style="white-space: pre-wrap;"></div>
  </div>
  <div id="description-textarea">
    <div id="textbox" contenteditable="true" style="white-space: pre-wrap;"></div>
  </div>
  {toggle_btn}
  {box_html}
  <button id="save-button" type="button" disabled>Save</button>
  <button id="delete-video-btn" type="button">Delete forever</button>
</ytcp-app>
<script>
{_READ_EDITABLE_JS}
const titleBox = document.querySelector('#title-textarea #textbox');
const descBox = document.querySelector('#description-textarea #textbox');
const saveBtn = document.getElementById('save-button');
const delBtn = document.getElementById('delete-video-btn');
titleBox.innerText = {_js(shown_title)};
descBox.innerText = {_js(shown_desc)};
const toggle = document.getElementById('toggle-button');
if (toggle) {{
  toggle.addEventListener('click', () => {{
    const sec = document.getElementById('more-section');
    if (sec) sec.style.display = 'block';
  }});
}}
function markDirty() {{ saveBtn.disabled = false; }}
titleBox.addEventListener('input', markDirty);
descBox.addEventListener('input', markDirty);
document.querySelectorAll('[role="checkbox"]').forEach((cb) => {{
  cb.addEventListener('click', () => {{
    const next = cb.getAttribute('aria-checked') === 'true' ? 'false' : 'true';
    cb.setAttribute('aria-checked', next);
    markDirty();
    if ({_js(flips_client)}) {{
      setTimeout(() => cb.setAttribute('aria-checked', 'false'), 120);
    }}
  }});
}});
saveBtn.addEventListener('click', async () => {{
  const cb = document.querySelector('[role="checkbox"]');
  const paid = cb ? cb.getAttribute('aria-checked') === 'true' : false;
  await fetch('/api/video/{vid}/save', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{
      title: readEditable(titleBox),
      description: readEditable(descBox),
      paid_promotion: paid,
    }}),
  }});
  saveBtn.disabled = true;
}});
delBtn.addEventListener('click', async () => {{
  await fetch('/api/video/{vid}/delete', {{method: 'POST'}});
}});
</script>
</body>
</html>"""

    def _render_upload_page(self) -> str:
        mode = self.upload_checkbox_mode
        checked = mode == "already_on"
        toggle_btn, box_html = self._checkbox_html(checked, mode if mode != "already_on" else "behind_show_more")
        flips_client = mode == "flips_back"
        return f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Upload - YouTube Studio</title></head>
<body>
<ytcp-app>
  <input id="file-input" type="file" />
  <div id="details-step" style="display:none">
    <div id="title-textarea"><div id="textbox" contenteditable="true" style="white-space: pre-wrap;"></div></div>
    <div id="description-textarea"><div id="textbox" contenteditable="true" style="white-space: pre-wrap;"></div></div>
    <tp-yt-paper-radio-button name="VIDEO_MADE_FOR_KIDS_NOT_MFK" tabindex="0">No, it is not made for kids</tp-yt-paper-radio-button>
    <tp-yt-paper-radio-button name="VIDEO_HAS_ALTERED_CONTENT_NO" tabindex="0">No</tp-yt-paper-radio-button>
    {toggle_btn}
    {box_html}
    <button id="next-button" type="button">Next</button>
  </div>
  <div id="visibility-step" style="display:none">
    <tp-yt-paper-radio-button name="PUBLIC" tabindex="0">Public</tp-yt-paper-radio-button>
    <span class="progress-label">Finished processing. Checks complete</span>
    <button id="done-button" type="button">Publish</button>
  </div>
  <div id="published-dialog" style="display:none">
    <a id="pub-link" href="#">Published</a>
    <button id="close-button" type="button">Close</button>
  </div>
</ytcp-app>
<script>
{_READ_EDITABLE_JS}
const fi = document.getElementById('file-input');
fi.addEventListener('change', () => {{
  document.getElementById('details-step').style.display = 'block';
}});
const toggle = document.getElementById('toggle-button');
if (toggle) {{
  toggle.addEventListener('click', () => {{
    const sec = document.getElementById('more-section');
    if (sec) sec.style.display = 'block';
  }});
}}
document.querySelectorAll('[role="checkbox"]').forEach((cb) => {{
  cb.addEventListener('click', () => {{
    const next = cb.getAttribute('aria-checked') === 'true' ? 'false' : 'true';
    cb.setAttribute('aria-checked', next);
    if ({_js(flips_client)}) {{
      setTimeout(() => cb.setAttribute('aria-checked', 'false'), 120);
    }}
  }});
}});
document.getElementById('next-button').addEventListener('click', () => {{
  document.getElementById('details-step').style.display = 'none';
  document.getElementById('visibility-step').style.display = 'block';
}});
document.getElementById('done-button').addEventListener('click', async () => {{
  const title = readEditable(document.querySelector('#title-textarea #textbox'));
  const description = readEditable(document.querySelector('#description-textarea #textbox'));
  const cb = document.querySelector('[role="checkbox"]');
  const paid = cb ? cb.getAttribute('aria-checked') === 'true' : false;
  const resp = await fetch('/api/upload/publish', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{title, description, paid_promotion: paid}}),
  }});
  const out = await resp.json();
  const link = document.getElementById('pub-link');
  link.href = 'https://youtu.be/' + out.video_id;
  link.innerText = 'https://youtu.be/' + out.video_id;
  document.getElementById('published-dialog').style.display = 'block';
}});
</script>
</body>
</html>"""

    def install(self, ctx: Any) -> None:
        port = self.port

        def handle(route: Any) -> None:
            req = route.request
            parsed = urlparse(req.url)
            host = (parsed.hostname or "").lower()
            if host not in ALLOWED_HOSTS:
                route.abort()
                return
            path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            local_url = f"http://127.0.0.1:{port}{path}"
            body = req.post_data_buffer if req.method == "POST" else None
            headers = {"X-Orig-Host": host}
            if req.headers.get("content-type"):
                headers["Content-Type"] = req.headers["content-type"]
            u_req = urllib.request.Request(local_url, data=body, headers=headers, method=req.method)
            try:
                with urllib.request.urlopen(u_req, timeout=15) as resp:
                    resp_body = resp.read()
                    resp_ctype = resp.headers.get("Content-Type") or "text/html; charset=utf-8"
                    route.fulfill(status=resp.status, body=resp_body, content_type=resp_ctype)
            except urllib.error.HTTPError as err:
                route.fulfill(status=err.code, body=err.read(), content_type="text/plain")

        ctx.route("**/*", handle)


def patch_studio(monkeypatch: Any, server: LocalStudioServer) -> Any:
    """Attach LocalStudioServer to real headless Chromium and remove artificial human sleeps."""
    from autoclip.post import browser as B
    from autoclip.post import youtube

    monkeypatch.setattr(B, "pause", lambda *_a, **_k: None)
    monkeypatch.setattr(B, "presence", lambda *_a, **_k: None)
    monkeypatch.setattr(youtube, "CHANNEL_POLL_MS", 100)
    monkeypatch.setattr(youtube, "CHANNEL_POLLS", 5)
    monkeypatch.setattr(youtube, "PUBLISH_WAIT_SECONDS", 5)
    monkeypatch.setattr(youtube, "PROCESSING_WAIT_SECONDS", 5)
    monkeypatch.setattr(youtube, "PROCESSING_POLL_SECONDS", 0.1)

    def local_check_short(video_id: str, *, client: Any | None = None) -> bool | None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/shorts/{video_id}",
            headers={"X-Orig-Host": "www.youtube.com"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status == 200
        except urllib.error.HTTPError:
            return False

    monkeypatch.setattr(youtube, "check_short", local_check_short)
    return patched_browser(monkeypatch, server)
