"""Shared fixtures for the autoclip suite.

Written from SPEC.md and INTERFACES.md only. Every external boundary is faked:

* the browser layer (patchright / playwright) is replaced at import time by a
  recording tripwire, so no real browser can ever start and tests can assert
  "the browser was never touched" or "nothing was uploaded";
* sockets are blocked (no live network) and attempts are recorded;
* subprocess launches are blocked and recorded;
* state lives in a temp AUTOCLIP_HOME (real sqlite via autoclip.db.connect).
"""
from __future__ import annotations

import dataclasses
import json
import re
import socket
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock

import pytest

import workerguard
from workerguard import (  # noqa: F401  no loop worker outlives its test
    pytest_runtest_call, pytest_runtest_protocol, pytest_runtest_setup, pytest_runtest_teardown,
    pytest_terminal_summary)

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# ---------------------------------------------------------------------------
# Browser tripwire. Installed BEFORE autoclip is imported by any test module.
# ---------------------------------------------------------------------------
# The fake marketplace page. Inactive (default): a bare mock that shows nothing and whose url is a
# mock. Active (via the `marketplace_page` fixture): url is an ordinary campaign page url and every
# text accessor returns `text`, so a test can show a status region reading "Submitted" (it appears
# only after the page was clicked) or show text that is not a confirmation, or nothing at all
# (text=""). Buttons and inputs exist; captcha, login and checkpoint elements do not.
#
# Accepting site (spec section 3). When `text` is a confirmation ("Submitted", "Thank you", "Pending review", ...)
# the marketplace behaves like a site that took the clip: once the link was typed and the confirm button was
# pressed ("pressed"), the submit form (the dialog, its link input and its checkbox) is no longer visible and the
# success text shows in a status/alert region and in the page text. Before that press the form is open and the
# success text is nowhere on the page. Any other text (empty, an error, "Join this campaign") is a site that did not
# take the clip: the form stays open. The requirements checkbox reads as checked (is_checked, aria-checked) once a
# check, set_checked(True) or a click on a checkbox, label or requirements text happened.
_PAGE = {"active": False, "text": "", "clicked": False, "typed": "", "button": True, "pressed": False, "ticked": False,
         "accepting": False}
_ACCEPT_RE = re.compile(r"submitted|submission received|thank you|success|pending|in review|under review", re.I)
_FORM_WORDS = ("input", "url", "link", "paste", "dialog", "modal", "form", "checkbox", "label", "requirement", "accept", "agree")
_CHECKBOX_WORDS = ("checkbox", "label", "requirement", "accept", "agree")
_BLOCK_WORDS = ("captcha", "login", "log in", "sign in", "password", "challenge", "checkpoint", "verify")
_PAGE_URL = "https://www.contentrewards.example/c/cr-1"
_TEXT_METHODS = {"inner_text", "text_content", "content", "inner_html", "title", "evaluate"}
_LIST_METHODS = {"all_inner_texts", "all_text_contents"}
_BUTTON_WORDS = ("button", "submit")
_WAIT_METHODS = {"wait_for_selector", "wait_for"}


def set_submit_button(available: bool) -> None:
    """Show or hide the marketplace submit button on the fake page (transient marketplace failure).

    While hidden, anything that looks for a button or a Submit control finds nothing (count 0,
    not visible) and waiting for it or clicking it times out. The status region is unaffected
    (it still appears only after a click)."""
    _PAGE["button"] = bool(available)


_LOCATOR_FACTORIES = {"locator", "get_by_role", "get_by_text", "get_by_label", "get_by_placeholder", "get_by_alt_text",
                      "get_by_title", "get_by_test_id", "filter", "nth", "and_", "or_", "frame_locator"}


def _own_sel(node) -> str:
    """The locator description a mock carries: the chain of selector calls that led to it (set in _get_child_mock).

    A MagicMock hands back ONE shared return value for every call of `page.locator(...)`, so a locator the bot keeps
    (the link input) cannot be told apart from the last one looked up. Locator factories therefore return a fresh
    child per call that remembers its own selector chain, and every method on it reads that chain."""
    try:
        return str(node.__dict__.get("_sel", ""))
    except AttributeError:
        return ""


def _own_leaf(node) -> str:
    """What the last locator call looked for (the target itself, without the containers it was searched in)."""
    try:
        return str(node.__dict__.get("_leaf", ""))
    except AttributeError:
        return ""


def _fmt_arg(x) -> str:
    return _own_sel(x) or repr(x)


def _selector_text(child, a, k) -> str:
    return (repr(a) + repr(k) + " " + _own_sel(child)).lower()


def _is_button_lookup(sel: str) -> bool:
    if "status" in sel or "alert" in sel or str(_PAGE["text"]).lower() in sel:
        return False
    return any(w in sel for w in _BUTTON_WORDS)


def _missing_button(child, a, k) -> bool:
    return bool(_PAGE["active"]) and not _PAGE["button"] and _is_button_lookup(_selector_text(child, a, k))


def _page_text() -> str:
    """The text the page shows now: an accepting site shows its success text only after the confirm press."""
    if _PAGE["accepting"] and not _PAGE["pressed"]:
        return ""
    return str(_PAGE["text"])


def _form_gone(sel: str) -> bool:
    """True when `sel` looks at the submit form (dialog, link input, checkbox) of a site that took the clip."""
    if not (_PAGE["accepting"] and _PAGE["pressed"]):
        return False
    if "status" in sel or "alert" in sel or str(_PAGE["text"]).lower() in sel:
        return False
    return any(w in sel for w in _FORM_WORDS)


def _timeout():
    return _ERRORS.setdefault("TimeoutError", type("TimeoutError", (Exception,), {}))("no submit button on the marketplace page")


class _Tripwire(MagicMock):
    """MagicMock whose page accessors can show a page decided at call time."""

    def __getattr__(self, name):
        if name == "url" and _PAGE["active"]:
            return _PAGE_URL
        return super().__getattr__(name)

    def _get_child_mock(self, /, **kw):
        child = super()._get_child_mock(**kw)
        name = kw.get("_new_name") or kw.get("name")
        parent = kw.get("_new_parent")
        psel = _own_sel(parent) if parent is not None else ""
        if psel and name and name != "()":
            object.__setattr__(child, "_sel", psel + "." + str(name))
        elif psel:
            object.__setattr__(child, "_sel", psel)
        if parent is not None and _own_leaf(parent):
            object.__setattr__(child, "_leaf", _own_leaf(parent))

        if name in _LOCATOR_FACTORIES:
            def made(*a, **k):
                fresh = child._get_child_mock(_new_parent=child, _new_name="()")
                desc = ", ".join([_fmt_arg(x) for x in a] + [f"{kk}={_fmt_arg(v)}" for kk, v in k.items()])
                object.__setattr__(fresh, "_sel", (psel + "." if psel else "") + f"{name}({desc})")
                if name not in {"filter", "nth", "and_", "or_"}:
                    object.__setattr__(fresh, "_leaf", f"{name}({desc})".lower())
                return fresh
            child.side_effect = made
            return child

        def answer(on_text, off=DEFAULT):
            def fn(*a, **k):
                return on_text() if _PAGE["active"] else off
            return fn

        if name in _TEXT_METHODS:
            child.side_effect = answer(_page_text)
        elif name in _LIST_METHODS:
            child.side_effect = answer(lambda: [_page_text()] if _page_text() else [])
        elif name == "goto":
            def navigated(*a, **k):
                if _PAGE["active"]:  # a fresh page load: the submit form is closed and unticked again
                    _PAGE.update(pressed=False, ticked=False, typed="")
                return DEFAULT
            child.side_effect = navigated
        elif name == "is_checked":
            child.side_effect = answer(lambda: bool(_PAGE["ticked"]))
        elif name == "is_disabled":
            # LI3: report disabled state from _PAGE["button"]
            child.side_effect = answer(lambda: not bool(_PAGE["button"]))
        elif name == "is_enabled":
            # LI3: report enabled state from _PAGE["button"]
            child.side_effect = answer(lambda: bool(_PAGE["button"]))
        elif name == "get_attribute":
            def attribute(*a, **k):
                if _PAGE["active"] and a:
                    attr = str(a[-1]).lower()
                    if attr in ("aria-checked", "checked"):
                        return ("true" if _PAGE["ticked"] else "false") if attr == "aria-checked" else (
                            "" if _PAGE["ticked"] else None)
                    if attr == "disabled":
                        # LI3: report disabled attribute from _PAGE["button"]
                        return None if _PAGE["button"] else ""
                    if attr == "aria-disabled":
                        # LI3: report aria-disabled attribute from _PAGE["button"]
                        return "false" if _PAGE["button"] else "true"
                return DEFAULT
            child.side_effect = attribute
        elif name in {"type", "insert_text"}:
            def typed(text="", *a, **k):
                if _PAGE["active"]:
                    _PAGE["typed"] += str(text)
                return DEFAULT
            child.side_effect = typed
        elif name == "fill":
            def filled(*a, **k):
                if _PAGE["active"] and a:
                    _PAGE["typed"] = str(a[-1])
                return DEFAULT
            child.side_effect = filled
        elif name == "input_value":
            child.side_effect = answer(lambda: _PAGE["typed"])
        elif name == "bounding_box":
            child.side_effect = answer(lambda: {"x": 100.0, "y": 100.0, "width": 120.0, "height": 40.0})
        elif name in {"click", "press", "check", "dispatch_event", "set_checked"}:
            def clicked(*a, **k):
                if _missing_button(child, a, k):
                    raise _timeout()
                if _PAGE["active"]:
                    _PAGE["clicked"] = True
                    sel = _selector_text(child, a, k)
                    if name == "check":
                        _PAGE["ticked"] = True
                    elif name == "set_checked":
                        _PAGE["ticked"] = bool(a[0]) if a else True
                    elif any(w in (_own_leaf(child) + repr(a)).lower() for w in _CHECKBOX_WORDS):
                        _PAGE["ticked"] = True
                    elif _PAGE["typed"]:
                        _PAGE["pressed"] = True  # the confirm button, pressed with the link typed
                return DEFAULT
            child.side_effect = clicked
        elif name in _WAIT_METHODS:
            def waited(*a, **k):
                if _missing_button(child, a, k):
                    raise _timeout()
                return DEFAULT
            child.side_effect = waited
        elif name in {"count", "is_visible"}:
            def region(*a, **k):
                if not _PAGE["active"]:
                    return DEFAULT
                if _missing_button(child, a, k):
                    return 0 if name == "count" else False
                sel = _selector_text(child, a, k)
                if any(w in sel for w in _BLOCK_WORDS):
                    shown = False  # no captcha, login or checkpoint on this page
                elif "status" in sel or "alert" in sel or str(_PAGE["text"]).lower() in sel:
                    # appears after the click (an accepting site: after the confirm press)
                    shown = bool(_PAGE["text"]) and (_PAGE["pressed"] if _PAGE["accepting"] else _PAGE["clicked"])
                elif _form_gone(sel):
                    shown = False  # the site took the clip: the submit form is closed
                else:
                    shown = True  # buttons, inputs and the rest of an ordinary page are there
                return (1 if shown else 0) if name == "count" else shown
            child.side_effect = region
        return child


_ROOT = _Tripwire(name="browser_tripwire")
_ERRORS: dict[str, type] = {}


class _FakeBrowserModule(types.ModuleType):
    def __init__(self, name: str):
        super().__init__(name)
        self.__path__ = []  # behave like a package so submodule imports work

    def __getattr__(self, attr: str):
        if attr.startswith("__"):
            raise AttributeError(attr)
        if attr.endswith(("Error", "Exception", "Timeout")):
            return _ERRORS.setdefault(attr, type(attr, (Exception,), {}))
        return getattr(_ROOT, attr)


for _name in (
    "patchright",
    "patchright.sync_api",
    "patchright.async_api",
    "playwright",
    "playwright.sync_api",
    "playwright.async_api",
):
    sys.modules[_name] = _FakeBrowserModule(_name)

_UPLOAD_MARKERS = ("set_input_files", "set_files", "expect_file_chooser")


class BrowserTripwire:
    """Read-only view over the fake browser layer."""

    def reset(self) -> None:
        _ROOT.reset_mock()

    @property
    def calls(self) -> list[str]:
        return [str(c[0]) for c in _ROOT.mock_calls]

    @property
    def touched(self) -> bool:
        return len(_ROOT.mock_calls) > 0

    @property
    def upload_calls(self) -> list[str]:
        return [c for c in self.calls if any(m in c for m in _UPLOAD_MARKERS)]


@pytest.fixture
def marketplace_page(monkeypatch):
    """Make the fake marketplace page show `text` in every status region and text accessor.

    Usage: marketplace_page("Submitted"). A page that shows text that is not a
    confirmation, or no text (""), must never be reported as submitted."""
    def _set(text: str = "Submitted") -> None:
        # Human pauses and confirmation waits are not under test: run them on a virtual clock that
        # moves forward on every sleep and a little on every read, so polling loops end at once.
        real_monotonic, real_time, offset = time.monotonic, time.time, [0.0]

        def _sleep(seconds=0, *_a, **_k):
            offset[0] += float(seconds or 0)

        def _tick(real):
            def clock():
                offset[0] += 0.05
                return real() + offset[0]
            return clock

        monkeypatch.setattr(time, "sleep", _sleep)
        monkeypatch.setattr(time, "monotonic", _tick(real_monotonic))
        monkeypatch.setattr(time, "time", _tick(real_time))
        _PAGE.update(active=True, text=text, clicked=False, typed="", pressed=False, ticked=False,
                     accepting=bool(_ACCEPT_RE.search(str(text))))

    yield _set
    _PAGE.update(active=False, text="", clicked=False, typed="", button=True, pressed=False, ticked=False,
                 accepting=False)


@pytest.fixture(autouse=True)
def browser():
    tw = BrowserTripwire()
    tw.reset()
    yield tw
    tw.reset()


# ---------------------------------------------------------------------------
# Network and subprocess guards (no live anything).
# ---------------------------------------------------------------------------
class Attempts:
    def __init__(self) -> None:
        self.net: list[str] = []
        self.proc: list[str] = []


_FFMPEG_BINS = frozenset({"ffmpeg", "ffprobe", "ffmpeg.exe", "ffprobe.exe"})


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allow_ffmpeg: explicit opt-in allowing only ffmpeg/ffprobe subprocess calls in editable clip tests",
    )


def _is_ffmpeg_cmd(args: tuple, kwargs: dict) -> bool:
    if kwargs.get("shell"):
        return False
    cmd = args[0] if args else kwargs.get("args")
    if isinstance(cmd, (list, tuple)) and cmd:
        exe = str(cmd[0])
    elif isinstance(cmd, (str, Path)):
        exe = str(cmd)
    else:
        return False
    return Path(exe).name.lower() in _FFMPEG_BINS


@pytest.fixture(autouse=True)
def guards(monkeypatch, request):
    att = Attempts()
    allow_ffmpeg = request.node.get_closest_marker("allow_ffmpeg") is not None

    def _net(*a, **k):
        if not workerguard.abandoned(f"network {repr(a)[:120]}"):
            att.net.append(repr(a)[:120])
        raise OSError("network is blocked in the autoclip test suite")

    def _wrap_proc(real_fn):
        def _proc(*a, **k):
            if allow_ffmpeg and _is_ffmpeg_cmd(a, k):
                return real_fn(*a, **k)
            if not workerguard.abandoned(f"subprocess {repr(a)[:120]}"):
                att.proc.append(repr(a)[:120])
            raise OSError("subprocess is blocked in the autoclip test suite")
        return _proc

    monkeypatch.setattr(socket.socket, "connect", _net)
    monkeypatch.setattr(socket, "create_connection", _net)
    monkeypatch.setattr(socket, "getaddrinfo", _net)
    monkeypatch.setattr(subprocess, "Popen", _wrap_proc(subprocess.Popen))
    monkeypatch.setattr(subprocess, "run", _wrap_proc(subprocess.run))
    monkeypatch.setattr(subprocess, "call", _wrap_proc(subprocess.call))
    monkeypatch.setattr(subprocess, "check_call", _wrap_proc(subprocess.check_call))
    monkeypatch.setattr(subprocess, "check_output", _wrap_proc(subprocess.check_output))
    return att

@pytest.fixture(autouse=True)
def plenty_of_disk(monkeypatch):
    """The machine running the suite must never decide what "low disk" means: report 2 TB total, 1 TB free.
    A test that fakes shutil.disk_usage itself patches after this autouse fixture, so its own fake wins."""
    import shutil
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage(2 * 10**12, 10**12, 10**12))


# ---------------------------------------------------------------------------
# Time helpers. Everything is timezone-aware UTC (see ASSUMPTIONS.md A1).
# ---------------------------------------------------------------------------
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def at(day: int, hour: int = 0, minute: int = 0, created: datetime = CREATED) -> datetime:
    """Moment on account day N (day 0 is the creation date) at hh:mm UTC."""
    return created + timedelta(days=day, hours=hour, minutes=minute)


def iso(dt: datetime) -> str:
    return dt.isoformat()


# The loop suites need "now" to be inside the active window (default 00:00 to 23:00 in the pacing zone),
# whatever the real wall clock says. Tests that seed posts or accounts relative to `loopkit.utcnow()`
# or run the loop on the real clock start from this fixed instant instead: Tuesday 2026-12-01 12:00 UTC.
# The regression tests in test_fleet_clock_window.py force other starts (00:10 and 23:30 UTC).
MIDDAY = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
_CLOCKED_NAMES = {"loop_accounts", "fleet_accounts", "utcnow", "fleet", "run_passes", "run_loop_once"}
_CLOCKED_KITS = {"loopkit", "fleetkit", "nichekit"}


@pytest.fixture(autouse=True)
def _midday_clock(request, monkeypatch):
    mod = request.module
    uses_kit = any(getattr(v, "__module__", None) in _CLOCKED_KITS and name in _CLOCKED_NAMES
                   for name, v in vars(mod).items())
    if not uses_kit:
        yield
        return
    from loopclock import FakeClock, active_clock

    if active_clock() is None:  # a module-scoped fixture may already run its own clock
        FakeClock(MIDDAY).install(monkeypatch)
    yield


@pytest.fixture(autouse=True)
def _member_rules_not_needed(request, _midday_clock, monkeypatch):
    """Member rules (spec-member.md): a joined Content Rewards campaign with nothing stored is blocked as
    "member rules not read" until its member page was read. The older suites build joined campaigns and expect them
    to be worked, so for them `memberrules.needed` answers False (every autoclip module bound to it is repointed).
    A test module that is about member rules sets `USES_MEMBER_RULES = True` and gets the real function."""
    if getattr(request.module, "USES_MEMBER_RULES", False):
        yield
        return
    try:
        import autoclip.memberrules as memberrules
    except ImportError:  # the module does not exist yet
        yield
        return
    original = getattr(memberrules, "needed", None)
    if original is not None:
        def not_needed(*_a, **_k):
            return False

        for name, mod in list(sys.modules.items()):
            if not name.startswith("autoclip") or mod is None:
                continue
            for attr, val in list(vars(mod).items()):
                if val is original:
                    monkeypatch.setattr(mod, attr, not_needed, raising=False)
    yield


def install_accepting_campaign_status(monkeypatch) -> None:
    """Make every campaign-status read answer "accepting" (the same stub the autouse fixture below installs). Module
    scoped fixtures that run the loop call this with their own `pytest.MonkeyPatch()`, because the function scoped
    autouse fixture is not active while a module scoped fixture runs."""
    try:
        import autoclip.campaignstatus as campaignstatus
    except ImportError:  # the module does not exist yet
        return
    original = campaignstatus.read_public

    def accepting(*_a, **_k):
        try:
            from loopclock import active_clock

            clock = active_clock()
            ts = clock.now() if clock is not None else datetime.now(timezone.utc)
        except Exception:  # noqa: BLE001
            ts = datetime.now(timezone.utc)
        return campaignstatus.Reading(accepting=True, reason="Accepting submissions", ts=ts)

    for name, mod in list(sys.modules.items()):
        if not name.startswith("autoclip") or mod is None:
            continue
        for attr, val in list(vars(mod).items()):
            if val is original:
                monkeypatch.setattr(mod, attr, accepting, raising=False)


@pytest.fixture(autouse=True)
def _campaign_status_accepting(request, _midday_clock, monkeypatch):
    """Paused campaigns (ROUND-SPEC "never post for a campaign that is not accepting"): before a Content Rewards clip is
    posted the bot reads the campaign's public detail page. No test may reach the network, so by default every read
    answers "accepting" with the test's own notion of now. A test module that scripts the reads itself sets
    `SCRIPTS_CAMPAIGN_STATUS = True` and gets the real function (it then replaces read_public on its own)."""
    if getattr(request.module, "SCRIPTS_CAMPAIGN_STATUS", False):
        yield
        return
    install_accepting_campaign_status(monkeypatch)
    yield


# ---------------------------------------------------------------------------
# Environment builder.
# ---------------------------------------------------------------------------
DEFAULT_ACCOUNTS = [
    {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": iso(CREATED)},
    {"id": "ig2", "platform": "instagram", "niche": "sports", "created_at": iso(CREATED)},
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": iso(CREATED)},
]


def _account_ids(cfg) -> set[str]:
    acc = getattr(cfg, "accounts", None)
    out: set[str] = set()
    if isinstance(acc, dict):
        out |= {str(k) for k in acc}
    elif isinstance(acc, (list, tuple)):
        for item in acc:
            if isinstance(item, str):
                out.add(item)
            elif isinstance(item, dict):
                for key in ("id", "account_id", "name"):
                    if key in item:
                        out.add(str(item[key]))
            else:
                for key in ("id", "account_id", "name"):
                    if hasattr(item, key):
                        out.add(str(getattr(item, key)))
    return out


def _layouts(accounts: list[dict], home: Path) -> list[dict]:
    def body(a: dict) -> dict:
        b = {k: v for k, v in a.items() if k != "id"}
        b.setdefault("profile_dir", str(home / "profiles" / a["id"]))
        b.setdefault("active_hours", [0, 23])
        return b

    keyed = {a["id"]: body(a) for a in accounts}
    return [
        {"accounts": keyed},
        keyed,
        {"accounts": [dict(id=a["id"], **body(a)) for a in accounts]},
    ]


class Seeder:
    """Inserts rows with plain SQL so tests do not depend on builder helpers."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self._n = 0
        self._campaigns: set[str] = set()
        self._sources: set[str] = set()
        self.clip_ids: dict[str, int] = {}

    def _next(self) -> int:
        self._n += 1
        return self._n

    def campaign(self, campaign) -> str:
        if campaign.id in self._campaigns:
            return campaign.id
        self._campaigns.add(campaign.id)
        payload = json.dumps(dataclasses.asdict(campaign), default=str)
        self.conn.execute(
            "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (campaign.id, campaign.source, campaign.url, payload, 0.0, "new", iso(CREATED)),
        )
        self.conn.commit()
        return campaign.id

    def clip(self, campaign_id: str, path: str) -> int:
        if path in self.clip_ids:
            return self.clip_ids[path]
        sha = f"sha-{self._next():04d}"
        if sha not in self._sources:
            self._sources.add(sha)
            self.conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                (sha, campaign_id, path + ".src", iso(CREATED)),
            )
        cid = self._next()
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (cid, campaign_id, sha, path, "{}", 80.0, "ready", iso(CREATED)),
        )
        self.conn.commit()
        self.clip_ids[path] = cid
        return cid

    def post(
        self,
        account_id: str,
        when: datetime | None,
        *,
        platform: str = "instagram",
        status: str = "published",
        campaign_id: str = "cr-1",
        video_path: str | None = None,
        key: str | None = None,
        post_url: str | None = None,
        post_id: str | None = None,
        verified_public: int = 1,
        short_confirmed: int = 1,
        evidence_dir: str | None = None,
        error: str | None = None,
    ) -> int:
        n = self._next()
        clip_id = self.clip(campaign_id, video_path or f"/tmp/autoclip-seed-{n}.mp4")
        pid = self._next()
        if post_url is None and status == "published":
            post_url = f"https://www.instagram.com/reel/SEED{pid}/"
        self.conn.execute(
            "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, "
            "post_url, post_id, verified_public, short_confirmed, evidence_dir, error, posted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid, clip_id, account_id, platform, key or f"seed-key-{pid}", status,
                post_url, post_id or (f"SEED{pid}" if status == "published" else None),
                verified_public, short_confirmed, evidence_dir, error,
                iso(when) if when else None,
            ),
        )
        self.conn.commit()
        return pid

    def event(self, account_id: str, when: datetime, kind: str, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
            (account_id, iso(when), kind, detail),
        )
        self.conn.commit()

    def submission(
        self, post_id: int, campaign_id: str, *, status: str = "submitted", ref: str = "mk-ref-1"
    ) -> int:
        sid = self._next()
        self.conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at) "
            "VALUES (?,?,?,?,?,?)",
            (sid, post_id, campaign_id, status, ref, iso(CREATED)),
        )
        self.conn.commit()
        return sid


@dataclasses.dataclass
class Env:
    home: Path
    cfg: object
    conn: object
    seed: Seeder

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(sql, params).fetchall()]

    def touch_pause(self) -> Path:
        p = self.home / "PAUSE"
        p.write_text("paused by test\n")
        return p


@pytest.fixture
def make_env(tmp_path, monkeypatch):
    """Factory: make_env(accounts=None, home_name="home") -> Env with a temp AUTOCLIP_HOME and db.

    A test that needs two separate worlds asks for a different `home_name` each time (a folder that may hold an open
    database connection is never moved or renamed: that fails on Windows)."""
    from autoclip import config, db  # imported late so the browser fakes are in place

    def _make(accounts: list[dict] | None = None, home_name: str = "home") -> Env:
        home = tmp_path / home_name
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("AUTOCLIP_HOME", str(home))
        monkeypatch.setenv("PUBLIKCLIP_REPO", str(tmp_path / "publikclip"))
        accounts = accounts or DEFAULT_ACCOUNTS
        for a in accounts:
            (home / "profiles" / a["id"]).mkdir(parents=True, exist_ok=True)
        wanted = {a["id"] for a in accounts}
        cfg = None
        for layout in _layouts(accounts, home):
            # JSON is valid YAML, so no yaml dependency is needed to write the file.
            (home / "accounts.yaml").write_text(json.dumps(layout, indent=2))
            cfg = config.load()
            if wanted <= _account_ids(cfg):
                break
        else:
            pytest.fail(
                "config.load() did not expose accounts from $AUTOCLIP_HOME/accounts.yaml "
                "in any known layout (mapping under 'accounts', top-level mapping, list). "
                "See tests/ASSUMPTIONS.md A2."
            )
        conn = db.connect(cfg)
        return Env(home=home, cfg=cfg, conn=conn, seed=Seeder(conn))

    return _make


# ---------------------------------------------------------------------------
# Campaign factory (scout, submit, caption).
# ---------------------------------------------------------------------------
def make_campaign(**over):
    from autoclip.types import Campaign

    base = dict(
        id="cr-1",
        source="contentrewards",
        url="https://www.contentrewards.example/c/cr-1",
        title="Clip the Daily Podcast",
        kind="clipping",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        min_views=1000,
        max_payout_per_clip=200.0,
        budget_total=10000.0,
        budget_spent=1000.0,
        ends_at="2026-12-06T00:00:00+00:00",
        requires_application=False,
        brief_text="Clip the best moments of the podcast episode and add captions.",
        source_footage_urls=["https://example.com/episode-1"],
        required_tags=["#acme"],
        required_mentions=["@acmepod"],
        payout_delay_days=3,
        fetched_at="2026-11-25T08:00:00+00:00",
        score=0.0,
        score_factors={},
    )
    base.update(over)
    return Campaign(**base)


@pytest.fixture
def campaign_factory():
    return make_campaign


# ---------------------------------------------------------------------------
# public_check fake (logged-out fetch).
# ---------------------------------------------------------------------------
class FakePublic:
    def __init__(self) -> None:
        self.result = True
        self.calls: list[str] = []

    def __call__(self, url, *a, **k):
        self.calls.append(url)
        return self.result


@pytest.fixture
def public(monkeypatch):
    import autoclip.post as postmod

    fake = FakePublic()
    monkeypatch.setattr(postmod, "public_check", fake, raising=False)
    try:
        import autoclip.submit as submod

        monkeypatch.setattr(submod, "public_check", fake, raising=False)
    except Exception:  # submit module absent: the test importing it will fail loudly
        pass
    return fake
