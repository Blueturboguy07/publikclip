"""Local HTTP server and real headless Chromium bridge for Content Rewards, YouTube Studio, and Instagram.

Every page runs inside REAL headless Chromium via realbrowser.patched_browser. Authoritative
server state (submitted appeals, uploaded file names/sizes/hashes, requested URLs) lives on
the local ThreadingHTTPServer. External network access is aborted.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

import contextlib
import sys
from realbrowser import real_patchright

ALLOWED_HOSTS = {
    "contentrewards.com",
    "www.contentrewards.com",
    "studio.youtube.com",
    "www.youtube.com",
    "youtube.com",
    "accounts.google.com",
    "www.instagram.com",
    "instagram.com",
}


def _js(val: Any) -> str:
    return json.dumps(val)


@dataclass
class SupportCase:
    case_id: str
    campaign_title: str
    clip_title: str = "Clutch Highlight"
    platform: str = "YouTube"
    views: str = "29.4K"
    phase: str = "Rejected"
    reviewer: str = "Alex"
    rejected_date: str = "2026-12-25"
    appealed: str = "Not yet"
    tab: str = "Inbox"  # Inbox | Waiting | Done
    status_text: str = "Your clip was rejected."
    decision_text: str = ""
    show_appeal_form: bool = True
    display_case_id: str | None = None
    extra_appealed_line: str | None = None


@dataclass
class StudioVideoPage:
    video_id: str
    title: str = "Clutch Highlight"
    views_text: str = "29.4K"
    watch_time_hours: str = "142.5"
    subscribers: str = "+23"
    avg_duration: str = "0:22"
    stayed_to_watch: str = "74.3%"
    likes_text: str = "82"
    comments_text: str = "5"
    engaged_views_text: str = "14.7K"
    traffic_sources: list[tuple[str, str]] = field(
        default_factory=lambda: [
            ("Shorts feed", "94.2%"),
            ("YouTube search", "3.1%"),
            ("Channel pages", "1.5%"),
            ("External", "0.8%"),
            ("Direct or unknown", "0.4%"),
        ]
    )
    geographies: list[tuple[str, str]] = field(
        default_factory=lambda: [
            ("United States", "54.2%"),
            ("United Kingdom", "9.1%"),
            ("Canada", "7.4%"),
        ]
    )
    tab_delay_ms: int = 0
    blank_first_ms: int = 0
    permission_denied: bool = False
    unreadable_error: bool = False
    # Period handling:
    # "since_published" -> already Since published
    # "button_switch" -> starts on Last 7 days (wrong numbers) with unselected "Since published" button
    # "dropdown_only" -> starts on Last 28 days (wrong numbers) with dropdown containing "Since published"
    # "dropdown_stuck" -> starts on Last 28 days (wrong numbers), menu opens but clicking does not change period
    # "other_lang_28d" -> non-English 28-day date text (wrong numbers); switches only if other_lang_switches=True
    period_mode: str = "since_published"
    wrong_period_views_text: str = "1.2K"
    wrong_period_traffic_sources: list[tuple[str, str]] | None = None
    period_label_other_lang: str = "Últimos 28 días"
    period_option_other_lang: str = "Desde la publicación"
    other_lang_switches: bool = False


class LocalAppealSite:
    """Authoritative local HTTP stand-in for Content Rewards Support, YouTube Studio, and Instagram."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requested_urls: list[str] = []
        self.launch_kwargs: list[dict[str, Any]] = []

        # --- Content Rewards Support state ---
        self.support_cases: list[SupportCase] = []
        self.submissions: list[dict[str, Any]] = []
        self.support_maxlength: int = 500
        self.support_omit_maxlength_attr: bool = False
        self.support_max_files: int = 5
        self.support_drop_file_names: set[str] = set()
        self.support_drop_wording: str = "default"
        self.support_clear_input_after_accept: bool = False
        self.support_show_heading: bool = True
        self.support_show_one_time_notice: bool = True
        self.support_show_textarea: bool = True
        self.support_show_file_input: bool = True
        self.support_show_start_button: bool = True
        self.support_start_button_disabled: bool = False
        self.support_redirect_login: bool = False
        self.support_security_check: bool = False
        self.support_show_sidebar_case_ids: bool = False
        self.support_submit_delay_s: float = 0.0
        self.support_get_delay_s: float = 0.0
        self.support_first_get_flag_path: str | None = None
        self.support_fail_after_record: bool = False
        self.support_opened_case_id_override: str | None = None
        self.support_post_submit_mode: str = "normal"
        self.support_other_case_id: str = "ffff9999"
        self.support_mutate_before_click: str = ""
        self.support_get_wait_file: str | None = None
        self.support_post_entered_flag_path: str | None = None
        self.support_post_wait_file: str | None = None
        self.support_post_recorded_flag_path: str | None = None
        self.support_post_after_wait_file: str | None = None

        # --- YouTube Studio state ---
        self.yt_signed_in_channel: str = "UCexpected1234567890"
        self.yt_videos: dict[str, StudioVideoPage] = {}
        self.yt_security_check: bool = False

        # --- Instagram state ---
        self.ig_signed_in_handle: str = "iggamer"
        self.ig_logged_out: bool = False
        self.ig_security_check: bool = False
        self.ig_dashboard_text: str = (
            "Professional dashboard\n"
            "Last 30 days account overview\n"
            "Accounts reached\n125.4K\n"
            "Accounts engaged\n18.2K\n"
            "Views\n412,500\n"
            "Likes\n9,800\n"
            "Comments\n420\n"
        )

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def start(self) -> "LocalAppealSite":
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                host = (self.headers.get("X-Orig-Host") or "").lower()
                site._handle_get(self, host)

            def do_POST(self) -> None:
                host = (self.headers.get("X-Orig-Host") or "").lower()
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                site._handle_post(self, host, raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> "LocalAppealSite":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def _send(self, h: BaseHTTPRequestHandler, status: int, body: bytes | str, ctype: str = "text/html; charset=utf-8") -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else body
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def _handle_get(self, h: BaseHTTPRequestHandler, host: str) -> None:
        parsed = urlparse(h.path)
        full_url = f"https://{host}{h.path}"
        with self._lock:
            self.requested_urls.append(full_url)

        if "contentrewards.com" in host:
            self._serve_cr_get(h, parsed.path)
            return
        if "studio.youtube.com" in host:
            self._serve_yt_studio_get(h, parsed.path)
            return
        if "youtube.com" in host:
            self._send(h, 200, "<html><body>Public YouTube Page</body></html>")
            return
        if "instagram.com" in host:
            self._serve_ig_get(h, parsed.path)
            return
        self._send(h, 404, "not found", "text/plain")

    def _handle_post(self, h: BaseHTTPRequestHandler, host: str, raw: bytes) -> None:
        parsed = urlparse(h.path)
        full_url = f"https://{host}{h.path}"
        with self._lock:
            self.requested_urls.append(full_url)

        if "contentrewards.com" in host and parsed.path == "/api/support/submit":
            payload = json.loads(raw.decode("utf-8") or "{}")
            if self.support_post_entered_flag_path:
                Path(self.support_post_entered_flag_path).write_text("1", encoding="utf-8")
            if self.support_post_wait_file:
                wait_p = Path(self.support_post_wait_file)
                end_t = time.monotonic() + 20.0
                while not wait_p.exists() and time.monotonic() < end_t:
                    time.sleep(0.03)
            delay = self.support_submit_delay_s
            if delay > 0:
                time.sleep(delay)
            case_id = str(payload.get("case_id") or "")
            text = str(payload.get("text") or "")
            # Real page enforces maxlength=500 and max 5 files server-side too
            files_in = payload.get("files") or []
            recorded_files = []
            for f in files_in[: self.support_max_files]:
                data_b64 = f.get("data_b64") or ""
                data = base64.b64decode(data_b64) if data_b64 else b""
                recorded_files.append(
                    {
                        "name": str(f.get("name") or ""),
                        "size": int(f.get("size") or len(data)),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
            with self._lock:
                self.submissions.append(
                    {
                        "case_id": case_id,
                        "text": text,
                        "files": recorded_files,
                        "ts": time.time(),
                    }
                )
                for c in self.support_cases:
                    if c.case_id == case_id:
                        c.appealed = "Yes"
                        c.phase = "Appealed"
                        c.tab = "Waiting"
                        c.show_appeal_form = False
                fail_after = self.support_fail_after_record
            if self.support_post_recorded_flag_path:
                Path(self.support_post_recorded_flag_path).write_text("1", encoding="utf-8")
            if self.support_post_after_wait_file:
                wait_p2 = Path(self.support_post_after_wait_file)
                end_t2 = time.monotonic() + 20.0
                while not wait_p2.exists() and time.monotonic() < end_t2:
                    time.sleep(0.03)
            if fail_after:
                self._send(h, 500, json.dumps({"ok": False, "error": "server crashed after recording"}), "application/json")
                return
            self._send(
                h,
                200,
                json.dumps({"ok": True, "case_id": case_id, "message": "Appeal submitted"}),
                "application/json",
            )
            return
        self._send(h, 404, "not found", "text/plain")

    # ---- Content Rewards Support stand-in pages ----

    def _serve_cr_get(self, h: BaseHTTPRequestHandler, path: str) -> None:
        if path.startswith("/login") or self.support_redirect_login:
            if not path.startswith("/login"):
                h.send_response(302)
                h.send_header("Location", "https://contentrewards.com/login")
                h.end_headers()
                return
            self._send(
                h,
                200,
                "<html><body><h1>Sign in to Content Rewards</h1>"
                "<form><input type='email' name='email'><input type='password' name='password'>"
                "<button type='submit'>Log in</button></form></body></html>",
            )
            return

        if self.support_security_check:
            self._send(
                h,
                200,
                "<html><head><title>Just a moment...</title></head>"
                "<body><h1>Verify you are human</h1>"
                "<p>Security check in progress. Complete the captcha challenge to continue.</p>"
                "<iframe src='about:blank' title='Cloudflare challenge captcha'></iframe>"
                "</body></html>",
            )
            return

        flag_path = self.support_first_get_flag_path
        get_delay = float(self.support_get_delay_s or 0.0)
        if flag_path:
            Path(flag_path).write_text("1", encoding="utf-8")
        if self.support_get_wait_file:
            wait_g = Path(self.support_get_wait_file)
            end_tg = time.monotonic() + 20.0
            while not wait_g.exists() and time.monotonic() < end_tg:
                time.sleep(0.03)
        if get_delay > 0:
            time.sleep(get_delay)

        with self._lock:
            cases_data = [
                {
                    "case_id": c.case_id,
                    "display_case_id": (
                        self.support_opened_case_id_override
                        if self.support_opened_case_id_override is not None
                        else (c.display_case_id if c.display_case_id is not None else c.case_id)
                    ),
                    "extra_appealed_line": c.extra_appealed_line,
                    "campaign_title": c.campaign_title,
                    "clip_title": c.clip_title,
                    "platform": c.platform,
                    "views": c.views,
                    "phase": c.phase,
                    "reviewer": c.reviewer,
                    "rejected_date": c.rejected_date,
                    "appealed": c.appealed,
                    "tab": c.tab,
                    "status_text": c.status_text,
                    "decision_text": c.decision_text,
                    "show_appeal_form": c.show_appeal_form,
                }
                for c in self.support_cases
            ]
            cfg_js = {
                "maxlength": self.support_maxlength,
                "omit_maxlength_attr": self.support_omit_maxlength_attr,
                "max_files": self.support_max_files,
                "drop_file_names": sorted(self.support_drop_file_names),
                "drop_wording": self.support_drop_wording,
                "clear_input_after_accept": self.support_clear_input_after_accept,
                "show_heading": self.support_show_heading,
                "show_one_time_notice": self.support_show_one_time_notice,
                "show_textarea": self.support_show_textarea,
                "show_file_input": self.support_show_file_input,
                "show_start_button": self.support_show_start_button,
                "start_button_disabled": self.support_start_button_disabled,
                "show_sidebar_case_ids": self.support_show_sidebar_case_ids,
                "post_submit_mode": self.support_post_submit_mode,
                "other_case_id": self.support_other_case_id,
                "mutate_before_click": self.support_mutate_before_click,
            }

        page_html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Content Rewards Support</title>
<style>
  body {{ font-family: sans-serif; margin: 0; display: flex; min-height: 100vh; background: #f8fafc; color: #0f172a; }}
  #sidebar {{ width: 320px; border-right: 1px solid #cbd5e1; padding: 16px; background: #ffffff; }}
  #main {{ flex: 1; padding: 24px; }}
  .tabs {{ display: flex; gap: 8px; margin-bottom: 12px; }}
  .tab-btn {{ padding: 6px 12px; border: 1px solid #cbd5e1; background: #f1f5f9; cursor: pointer; }}
  .tab-btn.active {{ background: #1e293b; color: #ffffff; }}
  .case-item {{ border: 1px solid #cbd5e1; border-radius: 8px; padding: 10px; margin-bottom: 8px; cursor: pointer; background: #fff; }}
  .case-item.selected {{ border-color: #2563eb; background: #eff6ff; }}
  .card {{ background: #ffffff; border: 1px solid #cbd5e1; border-radius: 10px; padding: 16px; margin-bottom: 16px; }}
  textarea {{ width: 100%; min-height: 110px; font-size: 14px; padding: 8px; }}
  .counter {{ font-size: 12px; color: #475569; text-align: right; margin-top: 4px; }}
  .file-list {{ margin: 8px 0; padding-left: 18px; }}
  .file-warn {{ color: #b91c1c; font-size: 13px; }}
  .details-grid {{ display: grid; grid-template-columns: 140px 1fr; gap: 4px 12px; }}
</style>
</head>
<body>
<div id="sidebar">
  <h2>Content Rewards Support</h2>
  <div class="tabs">
    <button type="button" class="tab-btn active" data-tab="Inbox">Inbox</button>
    <button type="button" class="tab-btn" data-tab="Waiting">Waiting</button>
    <button type="button" class="tab-btn" data-tab="Done">Done</button>
  </div>
  <div id="case-list"></div>
</div>
<div id="main">
  <div id="case-detail">Select a case</div>
</div>
<script>
const CASES = {_js(cases_data)};
const CFG = {_js(cfg_js)};
let currentTab = 'Inbox';
let selectedCaseId = null;
let acceptedFiles = [];

function esc(s) {{
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}}

function renderSidebar() {{
  const list = document.getElementById('case-list');
  list.innerHTML = '';
  const filtered = CASES.filter(c => c.tab === currentTab);
  filtered.forEach(c => {{
    const div = document.createElement('div');
    div.className = 'case-item' + (c.case_id === selectedCaseId ? ' selected' : '');
    div.dataset.caseId = c.case_id;
    let extra = CFG.show_sidebar_case_ids ? `<div class="cid">Case ${{esc(c.case_id)}}</div>` : '';
    div.innerHTML = `<div><strong>${{esc(c.campaign_title)}}</strong></div>`
      + `<div>${{esc(c.status_text)}}</div>`
      + `<div>Clip: ${{esc(c.clip_title)}}</div>`
      + extra;
    div.addEventListener('click', () => {{
      selectedCaseId = c.case_id;
      acceptedFiles = [];
      renderSidebar();
      renderDetail(c);
    }});
    list.appendChild(div);
  }});
}}

function renderFileList() {{
  const ul = document.getElementById('attached-file-list');
  if (!ul) return;
  ul.innerHTML = '';
  acceptedFiles.forEach(f => {{
    const li = document.createElement('li');
    li.textContent = `${{f.name}} (${{f.size}} bytes)`;
    ul.appendChild(li);
  }});
}}

function renderDetail(c) {{
  const main = document.getElementById('case-detail');
  if (!c) {{
    main.innerHTML = '<p>No case selected.</p>';
    return;
  }}
  let decisionHtml = c.decision_text ? `<div class="card"><h3>Decision</h3><p>${{esc(c.decision_text)}}</p></div>` : '';
  let formHtml = '';
  if (c.show_appeal_form) {{
    const heading = CFG.show_heading ? '<h2>Think this rejection is wrong?</h2>' : '<h2>Support response</h2>';
    const notice = CFG.show_one_time_notice
      ? '<p>You can appeal a clip only once. Up to 5 images, videos (max 50 MB), or PDFs (max 10 MB).</p>'
      : '<p>Send your message below.</p>';
    const textareaHtml = CFG.show_textarea
      ? `<textarea id="appeal-text" placeholder="Appeal explanation" ${{CFG.omit_maxlength_attr ? "" : `maxlength="${{CFG.maxlength}}"`}}></textarea>`
        + `<div class="counter" id="char-counter">0/${{CFG.maxlength}}</div>`
      : '';
    const fileHtml = CFG.show_file_input
      ? `<input id="appeal-files" type="file" multiple accept="image/*,video/*,.pdf" />`
        + `<div class="file-warn" id="file-warn"></div>`
        + `<ul class="file-list" id="attached-file-list"></ul>`
      : '';
    const btnHtml = CFG.show_start_button
      ? `<button type="button" id="start-appeal-btn" ${{CFG.start_button_disabled ? 'disabled' : ''}}>Start appeal</button>`
      : '';
    formHtml = `<div class="card" id="appeal-form-card">${{heading}}${{notice}}${{textareaHtml}}${{fileHtml}}${{btnHtml}}<div id="submit-status"></div></div>`;
  }}

  main.innerHTML = `
    <div class="card">
      <h1>${{esc(c.campaign_title)}}</h1>
      <p>${{esc(c.status_text)}}</p>
      <h3>Clip details</h3>
      <div class="details-grid">
        <div>Platform</div><div>${{esc(c.platform)}}</div>
        <div>Views</div><div>${{esc(c.views)}}</div>
        <div>Phase</div><div>${{esc(c.phase)}}</div>
        <div>Reviewer</div><div>${{esc(c.reviewer)}}</div>
        <div>Case ID</div><div id="detail-case-id">${{esc(c.display_case_id)}}</div>
        <div>Rejected</div><div>${{esc(c.rejected_date)}}</div>
        <div>Appealed</div><div id="detail-appealed">${{esc(c.appealed)}}</div>
        ${{c.extra_appealed_line ? `<div>Appealed</div><div>${{esc(c.extra_appealed_line)}}</div>` : ''}}
      </div>
    </div>
    ${{decisionHtml}}
    ${{formHtml}}
  `;

  const ta = document.getElementById('appeal-text');
  if (ta) {{
    const counter = document.getElementById('char-counter');
    const syncCounter = () => {{
      if (ta.value.length > CFG.maxlength) {{
        ta.value = ta.value.slice(0, CFG.maxlength);
      }}
      if (counter) counter.textContent = `${{ta.value.length}}/${{CFG.maxlength}}`;
    }};
    const maybeMutate = () => {{
      if (!ta.value) return;
      if (CFG.mutate_before_click === 'change_case_id') {{
        const cidEl = document.getElementById('detail-case-id');
        if (cidEl) cidEl.textContent = CFG.other_case_id || 'deadbeef';
      }} else if (CFG.mutate_before_click === 'change_appealed') {{
        const appEl = document.getElementById('detail-appealed');
        if (appEl) appEl.textContent = '2026-12-27';
      }} else if (CFG.mutate_before_click === 'tamper_textarea') {{
        if (!ta.value.endsWith(' [tampered]')) {{
          ta.value = ta.value + ' [tampered]';
        }}
      }}
    }};
    ta.addEventListener('input', () => {{ syncCounter(); maybeMutate(); }});
    ta.addEventListener('change', () => {{ syncCounter(); maybeMutate(); }});
    syncCounter();
  }}

  const fi = document.getElementById('appeal-files');
  if (fi) {{
    fi.addEventListener('change', async () => {{
      const warn = document.getElementById('file-warn');
      if (warn) warn.textContent = '';
      acceptedFiles = [];
      const chosen = Array.from(fi.files || []);
      let dropped = [];
      for (const f of chosen) {{
        if (CFG.drop_file_names.includes(f.name)) {{
          if (CFG.drop_wording === 'too_large') {{
            dropped.push(f.name + ' is too large');
          }} else if (CFG.drop_wording === 'could_not_be_added') {{
            dropped.push(f.name + ' could not be added');
          }} else if (CFG.drop_wording === 'skipped') {{
            dropped.push(f.name + ' was skipped');
          }} else if (CFG.drop_wording === 'silent_missing') {{
            // No warning text rendered, only omitted from accepted list and input.files
          }} else {{
            dropped.push(f.name + ' rejected');
          }}
          continue;
        }}
        const isVideo = /\\.(mp4|mov|webm)$/i.test(f.name);
        const maxBytes = isVideo ? 50 * 1024 * 1024 : 10 * 1024 * 1024;
        if (f.size > maxBytes) {{
          dropped.push(f.name + ' too large');
          continue;
        }}
        if (acceptedFiles.length >= CFG.max_files) {{
          dropped.push(f.name + ' refused (max ' + CFG.max_files + ' files)');
          continue;
        }}
        const buf = await f.arrayBuffer();
        const bytes = new Uint8Array(buf);
        let bin = '';
        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
        acceptedFiles.push({{ name: f.name, size: f.size, data_b64: btoa(bin) }});
      }}
      if (CFG.clear_input_after_accept) {{
        fi.value = '';
      }} else {{
        // Mirror real UI: strip refused files from the DOM input.files via DataTransfer
        try {{
          const dt = new DataTransfer();
          const keptNames = new Set(acceptedFiles.map(x => x.name));
          for (const f of chosen) {{
            if (keptNames.has(f.name)) {{
              dt.items.add(f);
              keptNames.delete(f.name);
            }}
          }}
          fi.files = dt.files;
        }} catch (e) {{}}
      }}
      if (dropped.length && warn) {{
        warn.textContent = CFG.drop_wording === 'default'
          ? ('File limit: ' + dropped.join(', '))
          : dropped.join('; ');
      }}
      renderFileList();
    }});
  }}

  const btn = document.getElementById('start-appeal-btn');
  if (btn) {{
    btn.addEventListener('click', async () => {{
      const taEl = document.getElementById('appeal-text');
      const textVal = taEl ? taEl.value : '';
      const statusEl = document.getElementById('submit-status');
      const resp = await fetch('/api/support/submit', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{
          case_id: c.case_id,
          text: textVal,
          files: acceptedFiles,
        }}),
      }});
      if (!resp.ok) {{
        if (statusEl) statusEl.textContent = 'Server error while submitting appeal';
        return;
      }}
      const mode = CFG.post_submit_mode || 'normal';
      const cidEl = document.getElementById('detail-case-id');
      const appEl = document.getElementById('detail-appealed');
      const mainEl = document.getElementById('case-detail');
      if (mode === 'with_date') {{
        c.appealed = '2026-12-28';
        c.phase = 'Appealed';
        c.show_appeal_form = false;
        if (appEl) appEl.textContent = '2026-12-28';
        const fc = document.getElementById('appeal-form-card');
        if (fc) fc.remove();
      }} else if (mode === 'no_date_status') {{
        c.appealed = 'Yes';
        c.phase = 'Appealed';
        c.show_appeal_form = false;
        if (appEl) appEl.textContent = 'Yes';
        const fc = document.getElementById('appeal-form-card');
        if (fc) fc.remove();
      }} else if (mode === 'success_msg_same_case') {{
        c.show_appeal_form = false;
        if (statusEl) statusEl.textContent = 'Your appeal was submitted.';
        btn.disabled = true;
      }} else if (mode === 'nothing') {{
        // Deliberately show no confirmation, keep form and Appealed: Not yet unchanged
      }} else if (mode === 'general_msg') {{
        if (mainEl) mainEl.innerHTML = '<div class="card"><h2>Success</h2><p>Your request was received. Thank you.</p></div>';
      }} else if (mode === 'other_case') {{
        const oc = CFG.other_case_id || 'ffff9999';
        if (cidEl) cidEl.textContent = oc;
        if (appEl) appEl.textContent = '2026-12-28';
        if (statusEl) statusEl.textContent = 'Appeal submitted. Waiting for review.';
        btn.disabled = true;
      }} else if (mode === 'unreadable_case') {{
        if (cidEl) cidEl.textContent = '';
        if (appEl) appEl.textContent = '2026-12-28';
        if (statusEl) statusEl.textContent = 'Appeal submitted.';
        btn.disabled = true;
      }} else if (mode === 'sign_in') {{
        window.location.href = 'https://contentrewards.com/login';
      }} else if (mode === 'lost_form') {{
        if (mainEl) mainEl.innerHTML = '<p>Page unavailable.</p>';
      }} else {{
        c.appealed = 'Yes';
        c.phase = 'Appealed';
        c.show_appeal_form = false;
        if (appEl) appEl.textContent = 'Yes';
        if (statusEl) statusEl.textContent = 'Appeal submitted. Waiting for review.';
        btn.disabled = true;
      }}
    }});
  }}
}}

document.querySelectorAll('.tab-btn').forEach(b => {{
  b.addEventListener('click', () => {{
    currentTab = b.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(x => x.classList.toggle('active', x === b));
    selectedCaseId = null;
    acceptedFiles = [];
    renderSidebar();
    const first = CASES.find(c => c.tab === currentTab);
    if (first) {{
      selectedCaseId = first.case_id;
      renderSidebar();
      renderDetail(first);
    }} else {{
      renderDetail(null);
    }}
  }});
}});

renderSidebar();
</script>
</body>
</html>"""
        self._send(h, 200, page_html)

    # ---- YouTube Studio stand-in pages ----

    def _serve_yt_studio_get(self, h: BaseHTTPRequestHandler, path: str) -> None:
        if self.yt_security_check:
            self._send(
                h,
                200,
                "<html><head><title>Verify it's you</title></head>"
                "<body><h1>Verify it's you</h1><p>Confirm your identity to continue.</p></body></html>",
            )
            return

        # Studio home / channel verification
        if path in ("/", "") or path.startswith("/channel/"):
            target_ch = self.yt_signed_in_channel
            if path.startswith("/channel/"):
                req_ch = path.split("/channel/", 1)[1].split("/", 1)[0]
                if req_ch != target_ch:
                    self._send(
                        h,
                        200,
                        f"<!doctype html><html><head><title>Redirecting - YouTube Studio</title>"
                        f"<script>window.location.replace('https://studio.youtube.com/channel/{html.escape(target_ch)}');</script>"
                        f"</head><body>Channel {html.escape(target_ch)}</body></html>",
                    )
                    return
            else:
                self._send(
                    h,
                    200,
                    f"<!doctype html><html><head><title>Redirecting - YouTube Studio</title>"
                    f"<script>window.location.replace('https://studio.youtube.com/channel/{html.escape(target_ch)}');</script>"
                    f"</head><body>Channel {html.escape(target_ch)}</body></html>",
                )
                return
            self._send(
                h,
                200,
                f"<!doctype html><html><head><title>Channel dashboard - YouTube Studio</title></head>"
                f"<body style='font-family:sans-serif;background:#fff;padding:24px;'>"
                f"<h1>Channel dashboard</h1><p>Channel ID: {html.escape(target_ch)}</p>"
                f"<div style='width:600px;height:200px;background:linear-gradient(90deg,#1d4ed8,#0ea5e9,#22c55e);'></div>"
                f"</body></html>",
            )
            return

        # Video analytics pages: /video/<vid>/analytics/<tab_slug>/period-since_publish
        if path.startswith("/video/"):
            parts = path.strip("/").split("/")
            vid = parts[1] if len(parts) > 1 else ""
            tab_slug = parts[3] if len(parts) > 3 else "tab-overview"
            v = self.yt_videos.get(vid)
            if v is None or v.unreadable_error:
                self._send(h, 404, "<html><body><h1>Video analytics unavailable</h1></body></html>")
                return
            if v.permission_denied:
                self._send(
                    h,
                    200,
                    "<html><body><h1>Oops, something went wrong.</h1>"
                    "<p>You don't have permission to view this page.</p></body></html>",
                )
                return
            self._send(h, 200, self._render_yt_video_analytics(v, tab_slug))
            return

        self._send(h, 404, "not found", "text/plain")

    def _render_yt_video_analytics(self, v: StudioVideoPage, initial_slug: str) -> str:
        slug_to_tab = {
            "tab-overview": "overview",
            "tab-reach_viewers": "reach",
            "tab-interest_viewers": "engagement",
            "tab-build_audience": "audience",
        }
        init_tab = slug_to_tab.get(initial_slug, "overview")
        v_js = {
            "video_id": v.video_id,
            "title": v.title,
            "views_text": v.views_text,
            "wrong_period_views_text": v.wrong_period_views_text,
            "watch_time_hours": v.watch_time_hours,
            "subscribers": v.subscribers,
            "avg_duration": v.avg_duration,
            "stayed_to_watch": v.stayed_to_watch,
            "likes_text": v.likes_text,
            "comments_text": v.comments_text,
            "engaged_views_text": v.engaged_views_text,
            "traffic_sources": v.traffic_sources,
            "geographies": v.geographies,
            "tab_delay_ms": v.tab_delay_ms,
            "blank_first_ms": v.blank_first_ms,
            "period_mode": v.period_mode,
            "wrong_period_traffic_sources": v.wrong_period_traffic_sources,
            "period_label_other_lang": v.period_label_other_lang,
            "period_option_other_lang": v.period_option_other_lang,
            "other_lang_switches": v.other_lang_switches,
            "init_tab": init_tab,
        }
        return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Video analytics - YouTube Studio</title>
<style>
  body {{ font-family: sans-serif; margin: 0; background: #ffffff; color: #0f172a; }}
  #app {{ padding: 20px; }}
  .tabs {{ display: flex; gap: 12px; border-bottom: 2px solid #cbd5e1; padding-bottom: 8px; margin-bottom: 16px; }}
  .tab {{ padding: 8px 14px; border: 1px solid #334155; background: #e2e8f0; cursor: pointer; font-weight: bold; }}
  .tab.active {{ background: #1d4ed8; color: #ffffff; }}
  .chart-bar {{ height: 22px; background: #2563eb; margin: 6px 0; }}
  .card {{ border: 2px solid #1e293b; border-radius: 8px; padding: 14px; margin-bottom: 14px; background: #f8fafc; }}
  #main-container {{ height: 900px; overflow-y: auto; }}
</style>
</head>
<body>
<div id="main-container">
  <div id="app" style="display:none;">
    <div id="header">
      <h1 id="video-title"></h1>
      <div id="period-controls"></div>
    </div>
    <div class="tabs" role="tablist">
      <button type="button" role="tab" class="tab" data-tab="overview">Overview</button>
      <button type="button" role="tab" class="tab" data-tab="reach">Reach</button>
      <button type="button" role="tab" class="tab" data-tab="engagement">Engagement</button>
      <button type="button" role="tab" class="tab" data-tab="audience">Audience</button>
    </div>
    <div id="tab-content"></div>
  </div>
</div>
<script>
const V = {_js(v_js)};
let activeTab = V.init_tab;
let isSincePublished = (V.period_mode === 'since_published');

function renderPeriodControls() {{
  const box = document.getElementById('period-controls');
  if (V.period_mode === 'since_published') {{
    box.innerHTML = '<button type="button" aria-pressed="true">Since published</button>';
  }} else if (V.period_mode === 'button_switch') {{
    box.innerHTML = '<span id="period-label">' + (isSincePublished ? 'Since published' : 'Last 7 days') + '</span> '
      + '<button type="button" id="since-pub-btn" aria-pressed="' + (isSincePublished ? 'true' : 'false') + '">Since published</button>';
    document.getElementById('since-pub-btn').addEventListener('click', () => {{
      isSincePublished = true;
      renderPeriodControls();
      renderTab(activeTab, 0);
    }});
  }} else if (V.period_mode === 'dropdown_only') {{
    box.innerHTML = '<button type="button" id="period-dropdown" aria-haspopup="listbox">Last 28 days</button>'
      + '<div id="period-menu" style="display:none;">'
      + '<div role="option" id="opt-since-pub">Since published</div>'
      + '</div>';
    document.getElementById('period-dropdown').addEventListener('click', () => {{
      document.getElementById('period-menu').style.display = 'block';
    }});
    document.getElementById('opt-since-pub').addEventListener('click', () => {{
      isSincePublished = true;
      document.getElementById('period-dropdown').textContent = 'Since published';
      document.getElementById('period-menu').style.display = 'none';
      renderTab(activeTab, 0);
    }});
  }} else if (V.period_mode === 'dropdown_stuck') {{
    box.innerHTML = '<button type="button" id="period-dropdown" aria-haspopup="listbox">Last 28 days</button>'
      + '<div id="period-menu" style="display:none;">'
      + '<div role="option" id="opt-since-pub">Since published</div>'
      + '</div>';
    document.getElementById('period-dropdown').addEventListener('click', () => {{
      document.getElementById('period-menu').style.display = 'block';
    }});
    document.getElementById('opt-since-pub').addEventListener('click', () => {{
      document.getElementById('period-menu').style.display = 'none';
      renderTab(activeTab, 0);
    }});
  }} else if (V.period_mode === 'other_lang_28d') {{
    const lbl = V.period_label_other_lang || 'Últimos 28 días';
    const opt = V.period_option_other_lang || 'Desde la publicación';
    box.innerHTML = '<button type="button" id="period-dropdown" aria-haspopup="listbox">' + lbl + '</button>'
      + '<div id="period-menu" style="display:none;">'
      + '<div role="option" id="opt-since-pub">' + opt + '</div>'
      + '</div>';
    document.getElementById('period-dropdown').addEventListener('click', () => {{
      document.getElementById('period-menu').style.display = 'block';
    }});
    document.getElementById('opt-since-pub').addEventListener('click', () => {{
      if (V.other_lang_switches) {{
        isSincePublished = true;
        document.getElementById('period-dropdown').textContent = opt;
      }}
      document.getElementById('period-menu').style.display = 'none';
      renderTab(activeTab, 0);
    }});
  }}
}}

function renderTab(tabName, delayMs) {{
  activeTab = tabName;
  document.querySelectorAll('[role="tab"]').forEach(b => {{
    b.classList.toggle('active', b.dataset.tab === tabName);
    b.setAttribute('aria-selected', b.dataset.tab === tabName ? 'true' : 'false');
  }});
  const box = document.getElementById('tab-content');
  box.innerHTML = '';
  const paint = () => {{
    const viewsNow = isSincePublished ? V.views_text : V.wrong_period_views_text;
    const trafficNow = (!isSincePublished && V.wrong_period_traffic_sources) ? V.wrong_period_traffic_sources : V.traffic_sources;
    const periodTag = isSincePublished
      ? (V.period_mode === 'other_lang_28d' ? (V.period_option_other_lang || 'Desde la publicación') : 'Since published')
      : (V.period_mode === 'other_lang_28d'
          ? (V.period_label_other_lang || 'Últimos 28 días')
          : ((V.period_mode === 'dropdown_only' || V.period_mode === 'dropdown_stuck') ? 'Last 28 days' : 'Last 7 days'));
    let bars = '';
    for (let i = 0; i < 6; i++) {{
      bars += `<div class="chart-bar" style="width:${{120 + i * 70}}px;background:${{i % 2 ? '#1e3a8a' : '#0284c7'}};"></div>`;
    }}
    if (tabName === 'overview') {{
      const summaryLine = isSincePublished
        ? `This video has gotten ${{viewsNow}} views since it was published`
        : `Views in ${{periodTag}}: ${{viewsNow}}`;
      box.innerHTML = `<div class="card"><h2>Overview (${{periodTag}})</h2>`
        + `<p>${{summaryLine}}</p>`
        + `<div>Views</div><div>${{viewsNow}}</div>`
        + `<div>Watch time (hours)</div><div>${{V.watch_time_hours}}</div>`
        + `<div>Subscribers</div><div>${{V.subscribers}}</div>`
        + `<div>Average view duration</div><div>${{V.avg_duration}}</div>`
        + `<div>${{V.stayed_to_watch}}</div><div>Stayed to watch</div>`
        + `<div>Likes</div><div>${{V.likes_text}}</div>`
        + `<div>Comments</div><div>${{V.comments_text}}</div>`
        + bars + `</div>`;
    }} else if (tabName === 'reach') {{
      const rows = trafficNow.map(([k, pct]) => `<div>${{k}}</div><div>${{pct}}</div>`).join('');
      box.innerHTML = `<div class="card"><h2>Reach (${{periodTag}})</h2>`
        + `<h3>How viewers found this Short</h3>`
        + rows
        + `<div>Views</div><div>${{viewsNow}}</div>`
        + bars + `</div>`;
    }} else if (tabName === 'engagement') {{
      box.innerHTML = `<div class="card"><h2>Engagement (${{periodTag}})</h2>`
        + `<div>Engaged views</div><div>${{V.engaged_views_text}}</div>`
        + `<div>Average view duration</div><div>${{V.avg_duration}}</div>`
        + `<div>${{V.stayed_to_watch}}</div><div>Stayed to watch</div>`
        + `<div>Watch time (hours)</div><div>${{V.watch_time_hours}}</div>`
        + `<div>Likes</div><div>${{V.likes_text}}</div>`
        + `<div>Comments</div><div>${{V.comments_text}}</div>`
        + bars + `</div>`;
    }} else if (tabName === 'audience') {{
      const geos = V.geographies.map(([k, pct]) => `<div>${{k}}</div><div>${{pct}}</div>`).join('');
      box.innerHTML = `<div class="card"><h2>Audience (${{periodTag}})</h2>`
        + `<h3>Top geographies</h3>`
        + geos
        + `<p>Returning viewers and unique viewers breakdown for this Short.</p>`
        + bars + `</div>`;
    }}
  }};
  if (delayMs > 0) {{
    setTimeout(paint, delayMs);
  }} else {{
    paint();
  }}
}}

document.querySelectorAll('[role="tab"]').forEach(b => {{
  b.addEventListener('click', () => renderTab(b.dataset.tab, V.tab_delay_ms));
}});

function boot() {{
  document.getElementById('app').style.display = 'block';
  document.getElementById('video-title').textContent = 'Video analytics: ' + V.title;
  renderPeriodControls();
  renderTab(V.init_tab, V.tab_delay_ms);
}}

if (V.blank_first_ms > 0) {{
  setTimeout(boot, V.blank_first_ms);
}} else {{
  boot();
}}
</script>
</body>
</html>"""

    # ---- Instagram stand-in pages ----

    def _serve_ig_get(self, h: BaseHTTPRequestHandler, path: str) -> None:
        if self.ig_security_check:
            self._send(
                h,
                200,
                "<html><body><h1>Suspicious Login Attempt</h1>"
                "<p>Complete the security challenge to continue.</p></body></html>",
            )
            return

        if self.ig_logged_out:
            self._send(
                h,
                200,
                "<html><body><nav><a href='/accounts/login/'>Log in</a></nav>"
                "<h1>Log in to Instagram</h1></body></html>",
            )
            return

        if path.startswith("/professional_dashboard"):
            lines_html = "".join(f"<div>{html.escape(ln)}</div>" for ln in self.ig_dashboard_text.splitlines())
            bars = "".join(
                f"<div style='height:20px;width:{150 + i * 80}px;background:#7c3aed;margin:8px 0;'></div>"
                for i in range(6)
            )
            self._send(
                h,
                200,
                f"<!doctype html><html><body style='font-family:sans-serif;background:#fff;padding:24px;'>"
                f"<nav><a href='/{html.escape(self.ig_signed_in_handle)}/'>Profile</a></nav>"
                f"<main style='border:2px solid #1e293b;padding:18px;'>{lines_html}{bars}</main>"
                f"</body></html>",
            )
            return

        # Instagram Home
        self._send(
            h,
            200,
            f"<!doctype html><html><body style='font-family:sans-serif;background:#fff;padding:24px;'>"
            f"<nav><a href='/'>Home</a> <a href='/{html.escape(self.ig_signed_in_handle)}/'>Profile (@{html.escape(self.ig_signed_in_handle)})</a></nav>"
            f"<h1>Instagram Feed</h1>"
            f"</body></html>",
        )

    # ---- Patchright route bridge ----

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

            # Use a no-redirect opener so 302 redirects update page.url in Chromium!
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            u_req = urllib.request.Request(local_url, data=body, headers=headers, method=req.method)
            try:
                with opener.open(u_req, timeout=15) as resp:
                    resp_body = resp.read()
                    resp_ctype = resp.headers.get("Content-Type") or "text/html; charset=utf-8"
                    route.fulfill(status=resp.status, body=resp_body, content_type=resp_ctype)
            except urllib.error.HTTPError as err:
                if err.code in (301, 302, 303, 307, 308) and err.headers.get("Location"):
                    route.fulfill(
                        status=err.code,
                        headers={"Location": err.headers["Location"]},
                        body=b"",
                        content_type="text/plain",
                    )
                else:
                    route.fulfill(status=err.code, body=err.read(), content_type="text/plain")

        ctx.route("**/*", handle)


class _PositionalChromium:
    def __init__(self, real: Any, site: LocalAppealSite) -> None:
        self._real = real
        self._site = site

    def launch_persistent_context(self, *args: Any, **kw: Any) -> Any:
        kw["headless"] = True
        if hasattr(self._site, "launch_kwargs"):
            self._site.launch_kwargs.append({"args": args, **kw})
        ctx = self._real.launch_persistent_context(*args, **kw)
        self._site.install(ctx)
        return ctx

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _PositionalPlaywright:
    def __init__(self, real: Any, site: LocalAppealSite) -> None:
        self.chromium = _PositionalChromium(real.chromium, site)
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _PositionalSyncPlaywright:
    def __init__(self, cm: Any, site: LocalAppealSite) -> None:
        self._cm = cm
        self._site = site

    def __enter__(self) -> _PositionalPlaywright:
        return _PositionalPlaywright(self._cm.__enter__(), self._site)

    def __exit__(self, *exc: Any) -> Any:
        return self._cm.__exit__(*exc)


@contextlib.contextmanager
def patch_appeal_browser(monkeypatch: Any, site: LocalAppealSite):
    """Wire LocalAppealSite to real headless Chromium (supporting positional & keyword launch args)."""
    from autoclip.post import browser as B
    from autoclip.post import youtube as yt

    monkeypatch.setattr(B, "pause", lambda *_a, **_k: None)
    monkeypatch.setattr(B, "presence", lambda *_a, **_k: None)
    monkeypatch.setattr(yt, "CHANNEL_POLL_MS", 80)
    monkeypatch.setattr(yt, "CHANNEL_POLLS", 5)

    real = real_patchright()
    shim = type(sys)("patchright.sync_api")
    shim.__dict__.update({k: v for k, v in vars(real["sync_api"]).items() if not k.startswith("__")})
    shim.sync_playwright = lambda: _PositionalSyncPlaywright(real["sync_api"].sync_playwright(), site)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "patchright", real["pkg"])
        m.setitem(sys.modules, "patchright.sync_api", shim)
        yield real


class RemoteAppealSiteProxy:
    """Client-side route proxy for a LocalAppealSite running in a parent process."""

    def __init__(self, port: int) -> None:
        self.port = int(port)
        self.launch_kwargs: list[dict[str, Any]] = []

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

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            u_req = urllib.request.Request(local_url, data=body, headers=headers, method=req.method)
            try:
                with opener.open(u_req, timeout=15) as resp:
                    resp_body = resp.read()
                    resp_ctype = resp.headers.get("Content-Type") or "text/html; charset=utf-8"
                    route.fulfill(status=resp.status, body=resp_body, content_type=resp_ctype)
            except urllib.error.HTTPError as err:
                if err.code in (301, 302, 303, 307, 308) and err.headers.get("Location"):
                    route.fulfill(
                        status=err.code,
                        headers={"Location": err.headers["Location"]},
                        body=b"",
                        content_type="text/plain",
                    )
                else:
                    route.fulfill(status=err.code, body=err.read(), content_type="text/plain")

        ctx.route("**/*", handle)


def install_appeal_browser_for_port(port: int) -> None:
    """Install LocalAppealSite routing in a standalone child process."""
    from autoclip.post import browser as B
    from autoclip.post import youtube as yt

    B.pause = lambda *_a, **_k: None
    B.presence = lambda *_a, **_k: None
    yt.CHANNEL_POLL_MS = 80
    yt.CHANNEL_POLLS = 5

    proxy = RemoteAppealSiteProxy(port)
    real = real_patchright()
    shim = type(sys)("patchright.sync_api")
    shim.__dict__.update({k: v for k, v in vars(real["sync_api"]).items() if not k.startswith("__")})
    shim.sync_playwright = lambda: _PositionalSyncPlaywright(real["sync_api"].sync_playwright(), proxy)  # type: ignore[arg-type]
    sys.modules["patchright"] = real["pkg"]
    sys.modules["patchright.sync_api"] = shim
