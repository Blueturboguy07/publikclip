"""Layer B capture of the self-improving layer (docs/SELF_IMPROVE.md section 4): classify a stage failure, give it a
signature, write a redacted failure bundle, stop retrying a broken lane after N identical failures, and pull
promoted fixes back in at loop start.

Pure Python, no LLM, never raises into the loop (H3, H4). Skipping a muted lane only ever makes the loop do less (H1).
The fixer job that edits code lives in `fixer.py` and is never called from the loop.
"""

from __future__ import annotations

import fnmatch
import html
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import time
import traceback
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Mapping, Protocol, Sequence

from . import db
from .config import Config, iso, log_event as _raw_log_event
from .types import SOURCE_VERDICT_MARKERS

# Kept out of VERDICT_PATTERNS on purpose (as before): a capture with this text still counts toward a mute; it is
# released by release_verdict_mutes instead.
UNSCOREABLE_MARKER = "no candidate produced a scoreable transcript"

# "no clip", "no music clip" and "no action clip" passed the rules: an answer about the footage.
NO_USABLE_CLIP_MARKER = "clip passed the profile rules"

# briefjudge.review: the campaign's own rules refused this one clip (SV5). Other clips of the lane still post.
BRIEF_REFUSAL_MARKERS = ("clipster check could not verify", "clipster check breaks")

STAGE = "selfheal"

CAPTURE_CLASSES = ("selector", "unknown")
MUTING_STATUSES = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")
DEFAULT_STAGES = ("scout", "render", "join", "post", "submit")
EM = chr(0x2014)

# A failure whose error text holds one of these is a content or policy verdict (a safety gate said no), not a code
# fault: a "fix" would weaken the gate. Never fixed, and never counted toward muting a lane. Case-insensitive substrings.
VERDICT_PATTERNS = (
    NO_USABLE_CLIP_MARKER,
    *(m for m in SOURCE_VERDICT_MARKERS if m != UNSCOREABLE_MARKER),
    "originality_",
    "brief_violation",
    "banned hashtag",
    *BRIEF_REFUSAL_MARKERS,
    "wrong youtube channel",  # post/youtube.py channel guard: the owner switches the channel, no code to fix
    "wrong tiktok handle",  # post/tiktok.py handle guard: the owner switches the account, no code to fix
)


def is_verdict(text: Any) -> bool:
    low = str(text or "").lower()
    return any(p in low for p in VERDICT_PATTERNS)


def is_brief_refusal(text: Any) -> bool:
    """SV5 and SV6: the campaign's own rules refused this one clip."""
    low = str(text or "").lower()
    return any(b in low for b in BRIEF_REFUSAL_MARKERS)


BUDGET_S = 5.0
GIT_TIMEOUT_S = 3.0
MAX_ASSET_BYTES = 2 * 1024 * 1024
LOG_LINE_MAX = 4096
LOG_TAIL_LINES = 60
MAX_BUNDLES = 200
MAX_SOURCE_FILES = 6
DECAY_DAYS = 7
SKIP_LOG_EVERY_S = 3600.0

DEFAULT_PRIVATE_PREFIXES: tuple[str, ...] = ()
DENY_SUBSTRINGS = ("Blueturboguy07/",)
DEFAULT_TEST_CMD = ["uv", "run", "pytest", "-q"]
AUTO_REMOTE = "auto"  # default push_remote: the single remote whose URL is allowlisted

PACKAGE_ROOT = Path(__file__).resolve().parents[2]  # the directory holding pyproject.toml and src/

_WARNED: set[str] = set()


# ---- git runner (protocol and default) ---------------------------------------------------------------------

class GitRunner(Protocol):
    def __call__(self, args: Sequence[str], cwd: Path, timeout_s: int = 60) -> subprocess.CompletedProcess: ...


def default_git(args: Sequence[str], cwd: Path, timeout_s: int = 60) -> subprocess.CompletedProcess:
    """The real `git`. Never prompts. Raises subprocess.TimeoutExpired or OSError like subprocess.run."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout_s, env=env)


def _g(git: Any, args: Sequence[str], cwd: Path, timeout_s: int = 60) -> subprocess.CompletedProcess:
    return (git or default_git)(list(args), Path(cwd), timeout_s)


def _out(cp: Any) -> str:
    return (getattr(cp, "stdout", "") or "").strip()


def _ok(cp: Any) -> bool:
    return getattr(cp, "returncode", 1) == 0


# ---- settings -------------------------------------------------------------------------------------------------

def _sh(cfg: Any) -> dict[str, Any]:
    raw = (getattr(cfg, "settings", None) or {}).get("selfheal")
    return raw if isinstance(raw, dict) else {}


def _warn_once(cfg: Any, key: str, msg: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    log_event(cfg, STAGE, "warn", msg)


def sh_setting(cfg: Any, name: str, default: Any) -> Any:
    """settings.selfheal.<name> read at call time; a bad type falls back to the default with one warning."""
    raw = _sh(cfg)
    if name not in raw:
        return default
    v = raw[name]
    ok = True
    if isinstance(default, bool):
        ok = isinstance(v, bool)
    elif isinstance(default, int):
        ok = isinstance(v, int) and not isinstance(v, bool) and v >= 1
    elif isinstance(default, (list, tuple)):
        ok = isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v)
        if ok:
            v = list(v)
    elif isinstance(default, str):
        ok = isinstance(v, str)
    if not ok:
        _warn_once(cfg, f"sh:{name}", f"settings.selfheal.{name} is invalid ({v!r}); using the default")
        return default
    return v


def enabled(cfg: Any) -> bool:
    return bool(sh_setting(cfg, "enabled", True))


def private_prefixes(cfg: Any) -> list[str]:
    return [str(x) for x in sh_setting(cfg, "private_url_prefixes", list(DEFAULT_PRIVATE_PREFIXES))]


# ---- classification, signature --------------------------------------------------------------------------------

def _is_instance(exc: BaseException | None, names: Sequence[str]) -> bool:
    if exc is None:
        return False
    try:
        from .post import browser as B

        classes: list[type] = [getattr(B, n) for n in names if hasattr(B, n)]
    except Exception:
        classes = []
    for c in classes:
        if isinstance(exc, c):
            return True
    return any(c.__name__ in names for c in type(exc).__mro__)


_BLOCKED_TOKENS = ("login_required", "captcha", "challenge", "action_block", "checkpoint")
_TRANSIENT_TOKENS = ("profile busy", "lock busy", " 429", " 502", " 503", " 504", "temporarily unavailable",
                     "name or service not known", "network is unreachable")
_ENV_TOOLS = ("ffmpeg", "uv", "chrome", "yt-dlp")
_ENV_TOKENS = ("disk full", "no space left", "permission denied", "command not found", "winerror 2",
               "modulenotfounderror")
_SELECTOR_TOKENS = ("waiting for selector", "waiting for locator", "locator(", "strict mode violation",
                    "element is not attached", "element is not visible", "no element", "selector",
                    "not found on page", "unexpected page", "button not found", "could not find")


def classify(exc: BaseException | None, message: str | None = None) -> str:
    """selector | unknown | blocked | transient | env. First matching rule wins (4.2)."""
    if message is not None:
        text = message
    elif exc is not None:
        text = f"{type(exc).__name__}: {exc}"
    else:
        text = ""
    text = text.lower()
    if _is_instance(exc, ("BlockedError",)) or any(t in text for t in _BLOCKED_TOKENS):
        return "blocked"
    transient_exc = _is_instance(exc, ("LockBusy", "ProfileBusy"))
    try:
        import httpx

        transient_exc = transient_exc or isinstance(exc, httpx.HTTPError)
    except Exception:
        pass
    if transient_exc or isinstance(exc, ConnectionError) or any(t in text for t in _TRANSIENT_TOKENS):
        return "transient"
    if ("no such file or directory" in text and any(t in text for t in _ENV_TOOLS)) or \
            any(t in text for t in _ENV_TOKENS):
        return "env"
    if _is_instance(exc, ("StepError",)) or any(t in text for t in _SELECTOR_TOKENS):
        return "selector"
    return "unknown"


_RE_URL = re.compile(r"https?://[^\s\"']+")
_RE_WIN_PATH = re.compile(r"[a-z]:\\[^\s'\"]+")
_RE_POSIX_PATH = re.compile(r"/[\w.\-/]{3,}")
_RE_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_RE_HEX = re.compile(r"[0-9a-f]{8,}")
_RE_DIGITS = re.compile(r"\d+")


def normalized_safe(msg: Any) -> str:
    """The stored form of a message's normalization: the message is redacted FIRST (normalizing first can unbalance
    quotes around a URL and hide a secret from the rules), then normalized, then redacted again because the 200
    character cut can end right after `token=`. The signature hash keeps using normalize_message on the raw text."""
    out = display_text(redact(normalize_message(redact(str(msg or "")[:50000]))))
    return _cut_dangling_key(out)


_DANGLING = re.compile(r"(?i)[\w.-]*(?:token|pass\w*|secret|sess\w*|sid|key|auth\w*|cookie|csrf\w*|bearer)[\w.-]*"
                       r"\s*[=:]\s*[\"'\\]*$")


def _cut_dangling_key(s: str) -> str:
    """A 200 character cut can end right after `token=` (the value fell past the cut); the bare key is dropped so no
    secret-looking tail is stored. Redaction already ran on the whole message, this only trims the very end."""
    return _DANGLING.sub("", s).rstrip()


def normalize_message(msg: str) -> str:
    s = str(msg or "").lower()
    s = _RE_URL.sub("<url>", s)
    s = _RE_WIN_PATH.sub("<path>", s)
    s = _RE_POSIX_PATH.sub("<path>", s)
    s = _RE_QUOTED.sub("<q>", s)
    s = _RE_HEX.sub("<hex>", s)
    s = _RE_DIGITS.sub("<n>", s)
    return " ".join(s.split())[:200]


def _package_dirs() -> list[Path]:
    dirs = [Path(__file__).resolve().parent]
    try:
        import publikclip_pipeline  # type: ignore

        dirs.append(Path(publikclip_pipeline.__file__).resolve().parent)
    except Exception:
        pass
    return dirs


def _rel_package_path(filename: str) -> str | None:
    """'autoclip/post/instagram.py' style path for a file under the autoclip or publikclip_pipeline package."""
    try:
        p = Path(filename).resolve()
    except (OSError, ValueError):
        return None
    for d in _package_dirs():
        try:
            return (d.name + "/" + p.relative_to(d).as_posix())
        except ValueError:
            continue
    parts = p.as_posix().split("/")
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] in ("autoclip", "publikclip_pipeline") and i < len(parts) - 1:
            rel = parts[i:]
            if len(rel) > 1 and rel[1] in ("tests", "test", "src", ".venv"):
                continue
            return "/".join(rel)
    return None


def _frames(tb: TracebackType | None) -> list[tuple[str, str, str]]:
    """(filename, function, 'pkg/relative.py') for each traceback frame inside the packages, outermost first."""
    out: list[tuple[str, str, str]] = []
    cur = tb
    while cur is not None:
        fn = cur.tb_frame.f_code.co_filename
        rel = _rel_package_path(fn)
        if rel:
            out.append((fn, cur.tb_frame.f_code.co_name, rel))
        cur = cur.tb_next
    return out


def top_frame(tb: TracebackType | None) -> str:
    fr = _frames(tb)
    if not fr:
        return ""
    _fn, func, rel = fr[-1]
    return f"{rel}:{func}"


def signature(stage: str, exc_type: str, message: str, top_frame: str) -> str:
    key = "\n".join([stage, exc_type, normalize_message(redact(str(message or "")[:50000])), top_frame])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def lane_for(stage: str, *, platform: str | None = None, source: str | None = None,
             adapter: str | None = None) -> str:
    def q(v: str | None) -> str:
        return (v or "").strip().lower() or "unknown"

    if stage == "scout":
        return f"scout:{q(adapter)}"
    if stage == "render":
        return "render"
    if stage == "join":
        return f"join:{q(source)}"
    if stage == "post":
        return f"post:{q(platform)}"
    if stage == "submit":
        return f"submit:{q(source)}"
    return f"{stage}:unknown"


# ---- redaction ------------------------------------------------------------------------------------------------

_KEYS_R3 = ("password", "passwd", "pwd", "pass", "token", "access_token", "refresh_token", "secret", "api_key",
            "apikey", "session", "sessionid", "sid", "csrftoken", "csrf_token", "fb_dtsg", "lsd", "ds_user_id",
            "sapisid", "otp", "code", "auth", "authorization", "enc_password", "encpassword", "enc_pass",
            "client_secret", "api-key", "x-api-key", "x-ig-www-claim", "data-api-key", "totp_secret",
            "xs", "datr", "rur", "shbid", "x-csrftoken", "x-csrf-token", "sess")
_KEYS_R4 = _KEYS_R3 + ("cookie", "set-cookie")
_KEY_ALT = "|".join(sorted(_KEYS_R3, key=len, reverse=True))
_KEY_ALT4 = "|".join(sorted(_KEYS_R4, key=len, reverse=True))

_Q = r"\\*[\"']"  # a quote, with the backslashes of a JSON string that was dumped again into a log line (any depth)

_R1 = re.compile(r"(?i)\b(set-cookie|cookie)\b[ \t]*:[ \t]*(?!<redacted>)[^\r\n]*")
_R2A = re.compile(r"(?i)\bauthorization\b[ \t]*:[ \t]*(?!<redacted>)[^\r\n]*")
_R2B = re.compile(r"(?i)\bBearer\s+(?!<)[A-Za-z0-9._~+/=-]+")
_R2C = re.compile(r"(?i)\bBasic\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}")
_R3 = re.compile(r"(?i)\b(" + _KEY_ALT + r")\b([ \t]*[=:][ \t]*)(?!<)(\\+[\"'][^\"'\\\s]*(?:\\+[\"'])?|\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\])\\]+)")
_R4 = re.compile(r"(?i)(" + _Q + r"(?:" + _KEY_ALT4 + r")" + _Q + r"\s*:\s*)(" + _Q + r")(?:(?!\2).)*\2")
# the same JSON keys with a bare value (a number, true, null): "code": 123456
_R4B = re.compile(r"(?i)(" + _Q + r"(?:" + _KEY_ALT4 + r")" + _Q + r"\s*:\s*)(?!\\*[\"']|<)(-?\w[\w.+-]*)")
# command line flags with a space separated value: --password hunter2, --pass x, --token abc, --api-key k
_R16 = re.compile(r"(?i)(?<![\w-])(--?(?:password|passwd|pass|pwd|token|access[-_]token|secret|client[-_]secret|api[-_]?key|"
                  r"auth[-_]?token|bearer)\b)([ \t]+)(?![-<])(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")
# netrc: `machine host login name password secret` on one line, or `password secret` on a line of its own
# the same flags inside an argv list or a quoted command: ['tool', '--password', 'x'] and "tool" "--password" "x"
_R16B = re.compile(r"(?i)(--?(?:password|passwd|pass|pwd|token|access[-_]token|secret|client[-_]secret|api[-_]?key|auth[-_]?token)"
                   r"[\"']?(?:\s*,\s*|\s+))([\"'])(?!-|<)((?:(?!\2).)+)\2")
# Facebook / Instagram cookie pairs; their values hold commas and colons (rur=CLN,123,17330:01f7...)
_R18 = re.compile(r"(?<![\w-])(xs|datr|rur|shbid|ds_user_id)(\s*=\s*)(?!<)[^\s;&\"'}\]]+")
# localStorage.setItem('sess', 'value') for a sensitive key
_R19 = re.compile(r"(?i)(\.setItem\(\s*(\\*[\"'])[^\"'\\]*(?:sess|token|auth|secret|pass|csrf|sid|key|jwt)[^\"'\\]*\2\s*,\s*)"
                  r"(\\*[\"'])((?:(?!\3).)*)\3")
_R17 = re.compile(r"(?im)((?:\b(?:machine|default)\b[^\n]{0,200}?\bpassword[ \t]+)|(?:^[ \t]*password[ \t]+))(?!<)(\S+)")
_R5 = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_R6 = re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
                 r"|xox[abprs]-[A-Za-z0-9-]{8,}|AKIA[0-9A-Z]{16}")
_R7 = re.compile(r"(?<![a-zA-Z0-9+.-])([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@")
_R8 = re.compile(r"(?i)([?&](?:token|key|sig|signature|code|access_token|session|sid|csrf\w*|fb_dtsg|lsd|password))="
                 r"(?!<redacted>)[^&\s#\"'<>]*")
_R9 = re.compile(r"(?i)((?:verification|security|login|confirmation|one-time)\s+code\b)([^0-9]{0,20}?)(\d{4,8})\b")
_R10 = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_R11 = re.compile(r"[A-Za-z0-9_+/=-]{32,}")
# six digit codes next to the words code, verify, verification, OTP or "is your" (either order, about 40 characters)
_CODE_WORDS = r"(?:verif\w*|code|otp|is\s+your)"
_R12A = re.compile(r"(?i)\b(" + _CODE_WORDS + r")\b([^0-9]{0,40}?)(?<![0-9])(\d{3}[ -]?\d{3})(?![0-9])")
_R12B = re.compile(r"(?i)(?<![0-9])(\d{3}[ -]?\d{3})(?![0-9])([^0-9]{0,40}?)\b(" + _CODE_WORDS + r")\b")
# bare Google style cookie pairs: HSID=, SSID=, APISID=, SAPISID=, __Secure-1PSID=, __Secure-3PSIDCC=, __Host-...=
_R13 = re.compile(r"(?<![A-Za-z0-9_])((?:__Secure-|__Host-)[\w.-]+|[A-Z][A-Z0-9]{0,6}SID(?:CC|TS)?|SID)(\s*=\s*)(?!<)[^\s;,&\"'}\]]+")
# proxy credentials as host:port:user:pass (an IPv4 address or a dotted host name first)
_R14 = re.compile(r"(?<![\w.-])((?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}):(\d{2,5}):(?!<redacted>)[^\s:@/,;\"']+:[^\s:@/,;\"']+")
# "token <value>" with no separator (the value has a digit and 8 or more characters)
_R15 = re.compile(r"(?i)(\btoken\s+)(?!<)(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,}")
# cookie objects: {"name": "sessionid", "value": "x", ...} (JSON, Playwright, Python repr), any key order
_COOKIE_OBJ = re.compile(r"\{[^{}]{0,3000}\}")
_CK_NAME = re.compile(r"(?i)" + _Q + r"(?:name|key)" + _Q + r"\s*:\s*(" + _Q + r")((?:(?!\1).)*)\1")
_CK_VALUE = re.compile(r"(?i)(" + _Q + r"value" + _Q + r"\s*:\s*)(" + _Q + r")((?:(?!\2).)*)\2")
_CK_META = re.compile(r"(?i)" + _Q + r"(?:domain|path|expires|httponly|secure|samesite|expirationdate)" + _Q + r"\s*:")
_CK_SENSITIVE = re.compile(r"(?i)^(?:xs|datr|rur|shbid)$|sess|csrf|token|sid|ds_user_id|auth|secret|pass|pwd|dtsg|lsd|otp|cookie|login|jwt|key|sapisid")
_COOKIES_LIST = re.compile(r"(?i)(" + _Q + r"cookies" + _Q + r"\s*:\s*\[)(.{0,200000}?)(\])", re.S)
_ANY_VALUE = _CK_VALUE


def _cookie_obj_secret(obj: str) -> re.Match | None:
    """The value match of a name/value object that must be redacted (sensitive name, or a cookie-shaped object), else None."""
    nm = _CK_NAME.search(obj)
    vm = _CK_VALUE.search(obj)
    if not nm or not vm:
        return None
    if _CK_SENSITIVE.search(nm.group(2)) or _CK_META.search(obj):
        return vm
    return None


def _redact_cookie_objs(s: str, stats: Counter) -> str:
    if "alue" not in s or ("ame" not in s and "ey" not in s):
        return s

    def obj(m: re.Match) -> str:
        t = m.group(0)
        vm = _cookie_obj_secret(t)
        if vm is None or vm.group(3) == "<redacted>":
            return t
        stats["R12"] += 1
        return t[:vm.start()] + f"{vm.group(1)}{vm.group(2)}<redacted>{vm.group(2)}" + t[vm.end():]

    s = _COOKIE_OBJ.sub(obj, s)
    if "ookies" in s:
        def lst(m: re.Match) -> str:
            body, n = _ANY_VALUE.subn(lambda v: f"{v.group(1)}{v.group(2)}<redacted>{v.group(2)}"
                                      if v.group(3) != "<redacted>" else v.group(0), m.group(2))
            stats["R12"] += n
            return m.group(1) + body + m.group(3)
        s = _COOKIES_LIST.sub(lst, s)
    return s


_ENC = re.compile(r"%[0-9A-Fa-f]{2}|&(?:quot|amp|apos|lt|gt|#\d{1,6}|#[xX][0-9A-Fa-f]{1,6});")


def _decode_levels(line: str) -> list[str]:
    """The line with percent and HTML entity escapes undone, one level at a time (up to three levels)."""
    out: list[str] = []
    cur = line
    for _ in range(3):
        nxt = urllib.parse.unquote(html.unescape(cur))
        if nxt == cur:
            break
        out.append(nxt)
        cur = nxt
    return out


def _redact_encoded(text: str, stats: Counter) -> str:
    """Percent encoded and HTML entity encoded strings hide their keys from every other rule. A line holding such
    escapes is decoded, and when the decoded line has something to redact the line is replaced by its redacted,
    decoded form (it never leaves the encoded secret in place)."""
    if not _ENC.search(text):
        return text
    parts = text.splitlines(keepends=True)
    changed = False
    for i, line in enumerate(parts):
        if not _ENC.search(line):
            continue
        body = line.rstrip("\r\n")
        tail = line[len(body):]
        levels = _decode_levels(body)
        if not levels:
            continue
        dec = levels[-1]
        c_dec, c_raw = Counter(), Counter()
        red = _redact_plain(dec, c_dec)
        _redact_plain(body, c_raw)
        if sum(c_dec.values()) > sum(c_raw.values()):  # decoding exposed something the encoded text hid
            stats["R16"] += 1
            parts[i] = red + tail
            changed = True
    return "".join(parts) if changed else text


_GIT_SHA = re.compile(r"[0-9a-f]{40}")
_KNOWN_EXT = re.compile(r"\.(?:py|js|ts|html|json|css|md|txt|log|ya?ml|toml|cfg|ini|png|jpe?g|gif|svg|pdf|csv|xml)\b", re.I)
_FS_MARKERS = ("site-packages", "/Users/", "/home/", "/private/", "/tmp/", "AppData", "\\Users\\")
_FS_START = re.compile(r"""^["'(\[]?(?:/|~/|[A-Za-z]:[\\/])""")
_URL_HOST = re.compile(r"://([^/\s?#\"'<>]*)")
_GOOD_HOSTS = ("instagram.com", "youtube.com", "youtu.be", "tiktok.com")


def _token_like_segment(seg: str) -> bool:
    """A single path segment that looks like a secret: 32+ characters, letters and digits, and no readable words
    (a part between - or _ of 20+ characters is not a word)."""
    if len(seg) < 32 or not (any(c.isalpha() for c in seg) and any(c.isdigit() for c in seg)):
        return False
    return any(len(part) >= 20 for part in re.split(r"[-_]", seg))


def _benign_long(m: re.Match) -> bool:
    """Long strings R11 must leave alone, nothing else: (d) a 40 hex git sha; (c) anything in an instagram.com,
    youtube.com or youtu.be URL; (a) directory and file name segments of a filesystem path; (b) a file name with a
    known extension. A secret in any other URL path (/reset/<token>/, /api/<key>/) is still redacted, and so is a
    token shaped segment of a path unless it is the file name itself."""
    v = m.group(0)
    if _GIT_SHA.fullmatch(v):
        return True
    s = m.string
    a, b = m.start(), m.end()
    while a > 0 and not s[a - 1].isspace():
        a -= 1
    end = b
    while end < len(s) and not s[end].isspace():
        end += 1
    run = s[a:end]
    host = _URL_HOST.search(run)
    if host:  # a URL: only the three named hosts are exempt, whatever else the string looks like
        h = host.group(1).rsplit("@", 1)[-1].split(":")[0].lower()
        return any(h == d or h.endswith("." + d) for d in _GOOD_HOSTS)
    ext_follows = bool(_KNOWN_EXT.match(s, b))
    segs = [x for x in re.split(r"[/\\]", v) if x]
    is_fs = bool(_FS_START.match(run)) or any(x in run for x in _FS_MARKERS)
    if not (is_fs or ext_follows):
        return False
    for k, seg in enumerate(segs):
        if _token_like_segment(seg) and not (ext_follows and k == len(segs) - 1):
            return False
    return True


def _redact(text: str, stats: Counter) -> str:
    if not isinstance(text, str):
        raise TypeError("redact() takes a str")
    if not text:
        return text
    if "<" in text:
        text = _html_fragment_rules(text, stats)
    return _redact_plain(_redact_encoded(text, stats), stats)


def _redact_plain(text: str, stats: Counter) -> str:

    def sub(rule: str, pat: re.Pattern, repl: Any, s: str) -> str:
        out, n = pat.subn(repl, s)
        if n:
            stats[rule] += n
        return out

    s = text
    s = sub("R1", _R1, lambda m: f"{m.group(1)}: <redacted>", s)
    s = sub("R2", _R2A, "Authorization: <redacted>", s)
    s = sub("R2", _R2B, "Bearer <redacted>", s)
    s = sub("R2", _R2C, "Basic <redacted>", s)
    s = sub("R5", _R5, "<jwt>", s)
    s = sub("R6", _R6, "<token>", s)
    s = sub("R7", _R7, lambda m: f"{m.group(1)}<redacted>@", s)
    s = sub("R16", _R16, lambda m: f"{m.group(1)}{m.group(2)}<redacted>", s)
    s = sub("R16", _R16B, lambda m: f"{m.group(1)}{m.group(2)}<redacted>{m.group(2)}", s)
    s = sub("R18", _R18, lambda m: f"{m.group(1)}{m.group(2)}<redacted>", s)
    s = sub("R19", _R19, lambda m: f"{m.group(1)}{m.group(3)}<redacted>{m.group(3)}", s)
    s = sub("R17", _R17, lambda m: f"{m.group(1)}<redacted>", s)
    s = sub("R4", _R4, lambda m: f"{m.group(1)}{m.group(2)}<redacted>{m.group(2)}", s)
    s = sub("R4", _R4B, lambda m: f"{m.group(1)}<redacted>", s)
    s = _redact_cookie_objs(s, stats)
    s = sub("R13", _R13, lambda m: f"{m.group(1)}{m.group(2)}<redacted>", s)
    s = sub("R14", _R14, lambda m: f"{m.group(1)}:{m.group(2)}:<redacted>:<redacted>", s)
    s = sub("R15", _R15, lambda m: f"{m.group(1)}<redacted>", s)
    s = sub("R9", _R9, lambda m: f"{m.group(1)}{m.group(2)}<code>", s)
    s = sub("R12", _R12A, lambda m: f"{m.group(1)}{m.group(2)}<code>", s)
    s = sub("R12", _R12B, lambda m: f"<code>{m.group(2)}{m.group(3)}", s)
    s = sub("R3", _R3, lambda m: f"{m.group(1)}=<redacted>", s)
    s = sub("R8", _R8, lambda m: f"{m.group(1)}=<redacted>", s)
    s = sub("R10", _R10, "<email>", s)

    def long_token(m: re.Match) -> str:
        v = m.group(0)
        if any(c.isalpha() for c in v) and any(c.isdigit() for c in v):
            if _benign_long(m):
                return v
            stats["R11"] += 1
            return "<token>"
        return v

    return _R11.sub(long_token, s)


def redact(text: str) -> str:
    return _redact(text, Counter())


_ATTRS = r"(?:[^>\"']|\"[^\"]*\"|'[^']*'){0,4000}"  # tag attributes, quote aware: a ">" inside a value does not end the tag
_SCRIPT = re.compile(r"(?is)(<script\b" + _ATTRS + r">).*?(?:</script[\s/]*>|\Z)")  # closing tag may have spaces, or be missing
_INPUT = re.compile(r"(?is)<input\b" + _ATTRS + r">")
_VALUE_ATTR = re.compile(r"""(?is)(\bvalue\s*=\s*)(?:(\\*["'])(?:(?!\2).)*\2|[^\s>]+)""")
_META = re.compile(r"(?is)<meta\b" + _ATTRS + r">")
_META_NAME = re.compile(r"""(?is)\b(?:name|property)\s*=\s*\\*["']?(csrf-token|csrf-param|fb_dtsg)""")
_CONTENT_ATTR = re.compile(r"""(?is)(\bcontent\s*=\s*)(?:(\\*["'])(?:(?!\2).)*\2|[^\s>]+)""")
_NONCE = re.compile(r"(?is)\s+nonce\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)")
_TAG = re.compile(r"<[a-zA-Z](?:[^<>\"']|\"[^\"]*\"|'[^']*'){0,4000}>")
_ATTR_PAIR = re.compile(r"""(?is)([\s/"']|\A<[a-zA-Z][\w:-]*)([\w:.-]+)(\s*=\s*)(?:(\\*["'])(?:(?!\4).)*\4|[^\s>"'\\][^\s>"']*)""")
_SENS_NAME = re.compile(r"(?i)csrf|token|session")


def _blank_sensitive_attrs(tag: str) -> str:
    """Empty the value of every attribute whose NAME holds csrf, token or session. Attributes are read pair by pair, so
    text inside another attribute's quoted value (an href with ?access_token=...) is never taken for an attribute."""
    out: list[str] = []
    pos = 0
    for m in _ATTR_PAIR.finditer(tag):
        if m.start() < pos:
            continue
        out.append(tag[pos:m.start()])
        if _SENS_NAME.search(m.group(2)):
            q = m.group(4) or '"'
            out.append(m.group(1) + m.group(2) + m.group(3) + q + q)
        else:
            out.append(m.group(0))
        pos = m.end()
    out.append(tag[pos:])
    return "".join(out)


_TAG_START = re.compile(r"<[a-zA-Z]")


def _blank_value(m: re.Match) -> str:
    """The attribute with its value emptied, keeping the quote style (and the backslashes of an escaped quote)."""
    q = m.group(2) or '"'
    return m.group(1) + q + q


def _blank_value_attrs(tag: str) -> str:
    return _VALUE_ATTR.sub(_blank_value, tag)


def _blank_content_attrs(tag: str) -> str:
    return _CONTENT_ATTR.sub(_blank_value, tag)


def _html_fragment_rules(text: str, stats: Counter) -> str:
    """The tag rules of redact_html (input values, csrf meta content, csrf/token/session attributes) for plain text
    that quotes markup, such as a Playwright error naming the element it could not use."""
    if not _TAG_START.search(text):
        return text
    h = _INPUT.sub(lambda m: _blank_value_attrs(m.group(0)), text)
    h = _META.sub(lambda m: _blank_content_attrs(m.group(0)) if _META_NAME.search(m.group(0)) else m.group(0), h)
    h = _TAG.sub(lambda m: _blank_sensitive_attrs(m.group(0)), h)
    if h != text:
        stats["R17"] += 1
    return h


def _redact_html(html: str, stats: Counter) -> str:
    if not isinstance(html, str):
        raise TypeError("redact_html() takes a str")
    h = _SCRIPT.sub(lambda m: m.group(1) + "</script>", html)
    h = _INPUT.sub(lambda m: _blank_value_attrs(m.group(0)), h)
    h = _META.sub(lambda m: _blank_content_attrs(m.group(0)) if _META_NAME.search(m.group(0)) else m.group(0), h)
    h = _NONCE.sub("", h)
    h = _TAG.sub(lambda m: _blank_sensitive_attrs(m.group(0)), h)
    return _redact(h, stats)


def redact_html(html: str) -> str:
    return _redact_html(html, Counter())


_STRICT_KEYS = ("password|passwd|pwd|enc_password|encpassword|enc_pass|token|access_token|refresh_token|secret|api_key|apikey"
                "|client_secret|api-key|x-api-key|x-ig-www-claim|data-api-key|totp_secret")
_QUOTED_KEYS = "sessionid|csrftoken|csrf_token|ds_user_id|sapisid|fb_dtsg|lsd|otp|session|auth|cookie|set-cookie"
_VAL = r"\\*[\"']?(?![\s\"'\\<])\S"  # a value that is not already <redacted>, at any escape depth
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(?:set-)?cookie\b\\*[\"']?\s*:\s*" + _VAL),
    re.compile(r"(?i)\bauthorization\b\\*[\"']?\s*:\s*" + _VAL),
    re.compile(r"(?i)\bBearer\s+(?!<)[A-Za-z0-9._~+/=-]{4,}"),
    re.compile(r"(?i)\bBasic\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}"),
    _R5,
    _R6,
    re.compile(r"(?i)\b(?:" + _STRICT_KEYS + r")\b\\*[\"']?\s*[=:]\s*" + _VAL),
    # JSON style keys that R3 does not touch as bare words (sessionid=... stays allowed), quoted at any escape depth
    re.compile(r"(?i)" + _Q + r"(?:" + _QUOTED_KEYS + r")" + _Q + r"\s*:\s*" + _VAL),
    re.compile(r"(?i)\b" + _CODE_WORDS + r"\b(?!\s*=)[^0-9]{0,40}?(?<![0-9])\d{3}[ -]?\d{3}(?![0-9])"),  # key=value is rule R3's
    re.compile(r"(?i)(?<![0-9])\d{3}[ -]?\d{3}(?![0-9])[^0-9]{0,40}?\b" + _CODE_WORDS + r"\b"),
    # an HTML attribute whose name holds csrf, token or session and that still has a value
    re.compile(r"(?i)<[a-zA-Z][^<>]{0,4000}?\b[\w:.-]*(?:csrf|token|session)[\w:.-]*\s*=\s*" + _VAL),
    # bare Google style cookie pairs, proxy credentials, "token <value>"
    re.compile(r"(?<![A-Za-z0-9_])(?:(?:__Secure-|__Host-)[\w.-]+|[A-Z][A-Z0-9]{0,6}SID(?:CC|TS)?|SID)\s*=\s*(?![<\s\"';,])\S"),
    re.compile(r"(?<![\w.-])(?:(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}):\d{2,5}:(?!<redacted>)"
               r"[^\s:@/,;\"']+:[^\s:@/,;\"']+"),
    re.compile(r"(?i)\btoken\s+(?!<)(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,}"),
    # a password input that still carries a value, in either attribute order
    re.compile(r"(?i)<input\b[^<>]{0,2000}?\btype\s*=\s*\\*[\"']?password\b[^<>]{0,2000}?\bvalue\s*=\s*\\*[\"']?(?![\"'\s>\\])"),
    re.compile(r"(?i)<input\b[^<>]{0,2000}?\bvalue\s*=\s*\\*[\"']?(?![\"'\s>\\])[^<>]{0,2000}?\btype\s*=\s*\\*[\"']?password\b"),
]


def contains_secret(text: str) -> bool:
    """Strict no-replacement scan used as the final guard before a bundle is written."""
    if not isinstance(text, str):
        raise TypeError("contains_secret() takes a str")
    if _plain_secret(text):
        return True
    if _ENC.search(text):  # a secret hidden behind percent or HTML entity escapes
        for line in text.splitlines():
            if _ENC.search(line) and any(_plain_secret(d) or _ENCODED_PAIR.search(d) for d in _decode_levels(line)):
                return True
    return False


# Once a line had to be decoded to be read, a session or csrf pair inside it counts as a secret even in the bare
# `name=value` form that a plain line may carry (rule R3 redacts those; the net only insists after decoding).
_ENCODED_PAIR = re.compile(r"(?i)\b(?:sessionid|csrftoken|csrf_token|ds_user_id|sapisid|fb_dtsg|lsd|session|sid)\b\s*[=:]\s*"
                           r"(?![<\s\"';,&])\S")


def _plain_secret(text: str) -> bool:
    if any(p.search(text) for p in _SECRET_PATTERNS):
        return True
    if "alue" in text and ("ame" in text or "ey" in text):
        for m in _COOKIE_OBJ.finditer(text):
            vm = _cookie_obj_secret(m.group(0))
            if vm is not None and vm.group(3) not in ("", "<redacted>"):
                return True
        for m in _COOKIES_LIST.finditer(text):
            if any(v.group(3) not in ("", "<redacted>") for v in _ANY_VALUE.finditer(m.group(2))):
                return True
    return False


# ---- bundle assets (a bundle is data from outside: its asset paths are confined to its own folder) -----------------

def asset_rel_ok(bid: str, rel: Any) -> bool:
    """Lexical check of a bundle's asset path: `<bundle id>/<name>`, relative, no `..`, no absolute or drive paths."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return False
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    parts = norm.split("/")
    if len(parts) < 2 or parts[0] != bid or any(p in ("", ".", "..") for p in parts):
        return False
    return True


def asset_path(fixes_dir: Path, bid: str, rel: Any, *, must_exist: bool = True) -> Path | None:
    """The file `rel` names inside fixes/<bid>/, or None. Rejects absolute paths, `..` segments, symlinks anywhere on
    the way (or as the file) and anything that resolves outside the bundle's own asset folder."""
    if not asset_rel_ok(bid, rel):
        return None
    try:
        base = Path(fixes_dir)
        cur = base
        for part in str(rel).replace("\\", "/").split("/"):
            cur = cur / part
            if cur.is_symlink():
                return None
        inside = (base / bid).resolve()
        target = cur.resolve()
        if inside != target and inside not in target.parents:
            return None
        if must_exist and not target.is_file():
            return None
        return cur
    except (OSError, ValueError):
        return None


def tree_has_symlink(root: Path) -> bool:
    try:
        return any(p.is_symlink() for p in [Path(root), *Path(root).rglob("*")])
    except OSError:
        return True


# ---- repositories (shared with fixer.py) ---------------------------------------------------------------------

def remote_url(root: Path, remote: str, git: Any = None) -> str | None:
    """The (insteadOf rewritten) fetch URL of `remote`, or None."""
    urls = remote_urls(root, remote, git)
    return urls[0] if urls else None


def remote_urls(root: Path, remote: str, git: Any = None, *, push: bool = False) -> list[str]:
    """Every effective URL of `remote`: with push=True the URLs a push really goes to. `git remote get-url --push
    --all` applies `remote.<name>.pushurl` (several allowed), `url.*.insteadOf` and `url.*.pushInsteadOf`."""
    args = ["remote", "get-url"] + (["--push"] if push else []) + ["--all", remote]
    try:
        cp = _g(git, args, root, 20)
    except Exception:
        return []
    if not _ok(cp):
        return []
    return [x.strip() for x in _out(cp).splitlines() if x.strip()]


def url_allowed(url: str | None, prefixes: Sequence[str]) -> bool:
    if not url:
        return False
    seen = [url]
    cur = url
    for _ in range(3):  # decode up to three levels so %252e cannot hide a dot
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        seen.append(nxt)
        cur = nxt
    for u in seen:
        low = u.lower()
        if any(bad.lower() in low for bad in DENY_SUBSTRINGS):
            return False
        if ".." in u or "%2e" in low or "\\" in u or any(ch in u for ch in "\r\n\t\x00") or " " in u:
            return False
        path = u.split("://", 1)[-1] if "://" in u else u.split(":", 1)[-1]
        if any(seg == "." for seg in path.replace("\\", "/").split("/")):
            return False
    return any(url.startswith(p) for p in prefixes)  # the default prefixes end in "/" so the match is on whole segments


def push_allowed(root: Path, remote: str, *, git: GitRunner | None = None,
                 prefixes: Sequence[str] | None = None) -> bool:
    """True iff EVERY effective push URL of `remote` (pushurl, insteadOf and pushInsteadOf applied) is allowlisted
    and none is denylisted. No URL, or a git error, means no."""
    pre = list(prefixes) if prefixes is not None else list(DEFAULT_PRIVATE_PREFIXES)
    urls = remote_urls(Path(root), remote, git, push=True)
    return bool(urls) and all(url_allowed(u, pre) for u in urls)


def fetch_allowed(root: Path, remote: str, *, git: GitRunner | None = None,
                  prefixes: Sequence[str] | None = None) -> bool:
    """True iff every effective fetch URL of `remote` is allowlisted."""
    pre = list(prefixes) if prefixes is not None else list(DEFAULT_PRIVATE_PREFIXES)
    urls = remote_urls(Path(root), remote, git)
    return bool(urls) and all(url_allowed(u, pre) for u in urls)


def _remote_names(root: Path, git: Any) -> list[str]:
    try:
        cp = _g(git, ["remote"], root, 20)
    except Exception:
        return []
    return [x.strip() for x in _out(cp).splitlines() if x.strip()] if _ok(cp) else []


def resolve_push_remote(root: Path, configured: str | None, git: Any, prefixes: Sequence[str]) -> str | None:
    """The configured remote when it exists and its push URLs are allowlisted. When it does not exist at all, another
    remote whose push URLs are all allowlisted. None means local only."""
    names = _remote_names(root, git)
    if not configured or configured == AUTO_REMOTE:
        ok = [n for n in sorted(names) if push_allowed(root, n, git=git, prefixes=prefixes)]
        return ok[0] if len(ok) == 1 else None
    if configured in names:
        return configured if push_allowed(root, configured, git=git, prefixes=prefixes) else None
    for n in sorted(names):
        if push_allowed(root, n, git=git, prefixes=prefixes):
            return n
    return None


def resolve_sync_remote(root: Path, configured: str | None, git: Any, prefixes: Sequence[str]) -> str | None:
    """Only the configured remote, and only when it exists and its fetch URLs are allowlisted. Never another remote."""
    names = _remote_names(root, git)
    if not configured or configured == AUTO_REMOTE:
        ok = [n for n in sorted(names) if fetch_allowed(root, n, git=git, prefixes=prefixes)]
        return ok[0] if len(ok) == 1 else None
    if configured not in names:
        return None
    return configured if fetch_allowed(root, configured, git=git, prefixes=prefixes) else None


def _expand(v: str) -> str:
    return os.path.expandvars(os.path.expanduser(v))


def repo_settings(cfg: Any, conn: sqlite3.Connection | None = None, git: Any = None) -> dict[str, dict[str, Any]]:
    """Resolved settings.selfheal.repos: name -> {root, base_branch, push_remote, test_cmd, test_cwd}.

    base_branch is the branch `fixes promote` fast-forwards. "auto" means the live checkout's branch but never main or
    master (see _auto_base); to deploy from main, set `base_branch: main` for that repo in settings.selfheal.repos."""
    raw = _sh(cfg).get("repos")
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for name, defaults in (
        ("autoclip", {"root": "auto", "base_branch": "auto", "push_remote": AUTO_REMOTE, "test_cmd": DEFAULT_TEST_CMD,
                      "test_cwd": "autoclip"}),
        ("publikclip", {"root": "${PUBLIKCLIP_REPO}", "base_branch": "autoclip", "push_remote": AUTO_REMOTE,
                        "test_cmd": DEFAULT_TEST_CMD, "test_cwd": "pipeline"}),
    ):
        user = raw.get(name) if isinstance(raw.get(name), dict) else {}
        d = {**defaults, **{k: v for k, v in (user or {}).items() if v not in (None, "")}}
        root_v = str(d["root"])
        if root_v == "auto":
            try:
                cp = _g(git, ["rev-parse", "--show-toplevel"], PACKAGE_ROOT, 20)
                root = Path(_out(cp)) if _ok(cp) and _out(cp) else PACKAGE_ROOT
            except Exception:
                root = PACKAGE_ROOT
        elif root_v == "${PUBLIKCLIP_REPO}":
            root = Path(os.environ.get("PUBLIKCLIP_REPO") or getattr(cfg, "publikclip_repo", "."))
        else:
            ex = _expand(root_v)
            root = Path(ex if "$" not in ex else str(getattr(cfg, "publikclip_repo", ".")))
        base = str(d["base_branch"])
        if base == "auto":
            base = _auto_base(conn, name, root, git)
        tc = d["test_cmd"]
        tc = [str(x) for x in tc] if isinstance(tc, (list, tuple)) and tc else list(DEFAULT_TEST_CMD)
        out[name] = {"root": root, "base_branch": base, "push_remote": str(d["push_remote"]), "test_cmd": tc,
                     "test_cwd": str(d["test_cwd"] or ".")}
    return out


NEVER_AUTO_BASE = ("main", "master")
AUTO_BASE_FALLBACK = "deploy"


def _auto_base(conn: sqlite3.Connection | None, name: str, root: Path, git: Any) -> str:
    """The deploy branch when settings.selfheal.repos.<name>.base_branch is "auto": the branch the live checkout is on,
    remembered in kv. It is NEVER main or master (and never a detached head): a fix reaches main only when the home
    names `base_branch: main` for that repo itself. Otherwise the answer is the `deploy` branch."""
    key = f"selfheal:base:{name}"
    if conn is not None:
        v = db.kv_get(conn, key)
        if v and v not in NEVER_AUTO_BASE:
            return v
    try:
        cp = _g(git, ["rev-parse", "--abbrev-ref", "HEAD"], root, 20)
        cur = _out(cp) if _ok(cp) else ""
    except Exception:
        cur = ""
    cur = cur if cur and cur != "HEAD" and cur not in NEVER_AUTO_BASE else AUTO_BASE_FALLBACK
    if conn is not None and cur:
        try:
            db.kv_set(conn, key, cur)
        except Exception:
            pass
    return cur


# ---- bundle writing ---------------------------------------------------------------------------------------

@dataclass
class CaptureResult:
    sig: str
    count: int
    status: str
    muted: bool
    bundle_path: Path | None
    classification: str
    lane: str


_LANE_FILES = {
    "post": lambda a: [f"post/{a}.py", "post/browser.py"],
    "submit": lambda a: [f"submit/{a}.py", "submit/__init__.py"],
    "join": lambda a: [f"submit/{a}.py"],
    "scout": lambda a: [f"scout/{a}.py", "scout/base.py"],
    "render": lambda a: ["clip.py"],
}

_CTX_KEYS = ("campaign_id", "account_id", "post_id", "platform", "source")


def _under(p: Path, base: Path) -> bool:
    try:
        p.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


def _which_repo(cfg: Any, file: Path) -> str:
    """'publikclip' for a file under cfg.publikclip_repo, else 'autoclip'. The autoclip package itself always counts
    as 'autoclip', even when it lives inside the publikclip checkout (the PC runs it from there)."""
    if _under(file, PACKAGE_ROOT):
        return "autoclip"
    return "publikclip" if _under(file, Path(getattr(cfg, "publikclip_repo", "/nonexistent"))) else "autoclip"


def _source_files(cfg: Any, lane: str, tb: TracebackType | None) -> list[dict[str, str]]:
    cands: list[Path] = []
    seen: set[Path] = set()
    for fn, _func, _rel in reversed(_frames(tb)):  # innermost first
        p = Path(fn).resolve()
        if p not in seen:
            seen.add(p)
            cands.append(p)
    kind, _, arg = lane.partition(":")
    pkg = Path(__file__).resolve().parent
    if kind in _LANE_FILES:
        for rel in _LANE_FILES[kind](arg):
            p = (pkg / rel).resolve()
            if p not in seen:
                seen.add(p)
                cands.append(p)
    out: list[dict[str, str]] = []
    for p in cands:
        if len(out) >= MAX_SOURCE_FILES:
            break
        if not p.is_file():
            continue
        repo = _which_repo(cfg, p)
        base = Path(getattr(cfg, "publikclip_repo", ".")).resolve() if repo == "publikclip" else PACKAGE_ROOT
        try:
            rel = p.relative_to(base).as_posix()
        except ValueError:
            rel = p.as_posix()
        try:
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            continue
        out.append({"repo": repo, "path": rel, "sha256": sha})
    return out


def _git_info(cfg: Any, deadline: float) -> dict[str, Any]:
    info: dict[str, Any] = {}
    roots = {"autoclip": PACKAGE_ROOT, "publikclip": Path(getattr(cfg, "publikclip_repo", "."))}
    for name, root in roots.items():
        entry: dict[str, Any] = {"root": str(root), "sha": None, "branch": None, "dirty": False}

        def run(args: list[str]) -> str | None:
            left = deadline - time.monotonic()
            if left <= 0 or not root.exists():
                return None
            try:
                cp = default_git(args, root, max(1, int(min(GIT_TIMEOUT_S, left))))
            except Exception:
                return None
            return _out(cp) if _ok(cp) else None

        sha = run(["rev-parse", "HEAD"])
        if sha:
            entry["sha"] = sha
            entry["branch"] = run(["rev-parse", "--abbrev-ref", "HEAD"])
            st = run(["status", "--porcelain"])
            entry["dirty"] = bool(st)
        info[name] = entry
    return info


def _log_tail(cfg: Any, stage: str, stats: Counter) -> list[str]:
    names = ["clip" if stage == "render" else stage, "loop"]
    merged: list[tuple[str, str]] = []
    for nm in dict.fromkeys(names):
        p = Path(cfg.logs_dir) / f"{nm}.jsonl"
        try:
            with open(p, "rb") as fh:
                data = fh.read()[-400_000:]
            lines = data.decode("utf-8", errors="replace").splitlines()[-LOG_TAIL_LINES:]
        except OSError:
            continue
        for ln in lines:
            ln = ln[:LOG_LINE_MAX]
            ts = ""
            try:
                v = json.loads(ln)
                ts = str(v.get("ts", "")) if isinstance(v, dict) else ""
            except ValueError:
                pass
            merged.append((ts, ln))
    merged.sort(key=lambda t: t[0])
    return [_red(ln, stats) for _ts, ln in merged[-LOG_TAIL_LINES:]]


def _newest(directory: Path, pattern: str) -> Path | None:
    try:
        files = [p for p in directory.rglob(pattern) if p.is_file()]
    except OSError:
        return None
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def _bundle_id(fixes: Path, now: datetime, stage: str) -> str:
    stem = f"{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{stage}"
    bid, n = stem, 1
    while (fixes / f"{bid}.json").exists():
        n += 1
        bid = f"{stem}-{n}"
    return bid


def _format_chars() -> str:
    """Every Unicode format (Cf) character: bidi marks and overrides, isolates, zero width, joiners, BOM, tags."""
    import sys
    import unicodedata
    return "".join(re.escape(chr(c)) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Cf")


_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f" + _format_chars() + "]")  # all but newline and tab, plus Cf
EM_DASH = chr(0x2014)
EN_DASH = chr(0x2013)


def strip_controls(text: str) -> str:
    """Control characters (ESC, NUL, CR, BEL ...) other than newline and tab removed, from text kept or shown."""
    return _CONTROLS.sub("", text) if isinstance(text, str) else text


def display_text(text: str) -> str:
    """Stored error text as shown to the owner: no control or format characters, no em or en dash."""
    return strip_controls(text).replace(EM_DASH, "-").replace(EN_DASH, "-") if isinstance(text, str) else text


def log_event(cfg: Any, stage: str, level: str = "info", msg: str = "", **fields: Any) -> None:
    """config.log_event with every text sink cleaned (log line, needs-you.md, toast): a lane or error text can come
    from a page or an exception and carry escape sequences, bidi marks or dashes."""
    _raw_log_event(cfg, stage, level, display_text(msg),
                   **{k: (display_text(v) if isinstance(v, str) else v) for k, v in fields.items()})


def _red(text: str, stats: Counter) -> str:
    """The public redact(), looked up at call time (so it can be replaced), with rule counts from the internal one.
    Control characters are removed from what is stored."""
    out = display_text(redact(text))
    if out != text:
        _redact(text, stats)
    return out


def _dashless(v: Any) -> Any:
    """Every text value in a bundle with em and en dashes written as a hyphen (the dashes come from exception text)."""
    if isinstance(v, str):
        return v.replace(EM_DASH, "-").replace(EN_DASH, "-")
    if isinstance(v, dict):
        return {k: _dashless(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_dashless(x) for x in v]
    return v


def _red_html(html: str, stats: Counter) -> str:
    out = redact_html(html)
    if out != html:
        _redact_html(html, stats)
    return out


def _write_bundle(conn: sqlite3.Connection, cfg: Any, *, sig: str, stage: str, lane: str, classification: str,
                  attempt: int, exc: BaseException | None, message: str, ctx: Mapping[str, Any] | None,
                  evidence_dir: Path | str | None, now: datetime, deadline: float) -> Path | None:
    """Write one bundle (4.5). Returns its path, or None when nothing was written."""
    stats: Counter = Counter()
    fixes = Path(cfg.home) / "fixes"
    fixes.mkdir(parents=True, exist_ok=True)
    bid = _bundle_id(fixes, now, stage)
    tb = exc.__traceback__ if exc is not None else None
    tb_text = ""
    if exc is not None:
        tb_text = "".join(traceback.format_exception(type(exc), exc, tb))[-20000:]
    err_type = type(exc).__name__ if exc is not None else "Error"
    page_rel = shot_rel = None
    assets = fixes / bid
    if evidence_dir:
        ev = Path(evidence_dir)
        if ev.is_dir():
            html = _newest(ev, "*.html")
            if html is not None and html.stat().st_size <= MAX_ASSET_BYTES:
                try:
                    assets.mkdir(parents=True, exist_ok=True)
                    (assets / "page.html").write_text(
                        _red_html(html.read_text(encoding="utf-8", errors="replace"), stats), encoding="utf-8")
                    page_rel = f"{bid}/page.html"
                except OSError:
                    page_rel = None
            png = _newest(ev, "*.png")
            if png is not None and png.stat().st_size <= MAX_ASSET_BYTES:
                try:
                    assets.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(png, assets / "screenshot.png")
                    shot_rel = f"{bid}/screenshot.png"
                except OSError:
                    shot_rel = None
    context = {k: (ctx or {}).get(k) for k in _CTX_KEYS if (ctx or {}).get(k) is not None}
    context = {k: (v if not isinstance(v, str) or "?" not in v else v.split("?", 1)[0]) for k, v in context.items()}
    context = {k: (_red(v, stats) if isinstance(v, str) else v) for k, v in context.items()}  # emails, tokens in a source
    try:
        from . import __version__ as ver
    except Exception:
        ver = ""
    srcs = _source_files(cfg, lane, tb)
    body: dict[str, Any] = {
        "schema": 1, "id": bid, "created_at": now.astimezone(timezone.utc).isoformat(), "signature": sig,
        "stage": stage, "lane": lane, "classification": classification, "attempt": attempt,
        "error": {"type": err_type, "message": _red(message, stats),
                  "normalized": normalized_safe(message)},
        "traceback": _red(tb_text, stats) if tb_text else "",
        "top_frame": top_frame(tb),
        "page_html": page_rel, "screenshot": shot_rel,
        "log_tail": _log_tail(cfg, stage, stats),
        "source_files": srcs,
        "git": _git_info(cfg, deadline),
        "context": context,
        "env": {"os": platform.platform(), "python": platform.python_version(), "autoclip_version": ver},
        "redaction": {"rules": [], "replacements": 0},
    }

    def finish() -> str:
        body["redaction"] = {"rules": sorted(stats), "replacements": int(sum(stats.values()))}
        return json.dumps(_dashless(body), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    def page_has_secret() -> bool:
        p = assets / "page.html"
        try:
            return p.is_file() and contains_secret(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return False

    text = finish()
    if contains_secret(text) or page_has_secret():
        body["page_html"] = None
        try:
            (assets / "page.html").unlink(missing_ok=True)
        except OSError:
            pass
        text = finish()
        if contains_secret(text):
            body["log_tail"] = []
            text = finish()
    if contains_secret(text):
        shutil.rmtree(assets, ignore_errors=True)
        log_event(cfg, STAGE, "error", "selfheal: bundle dropped, secret pattern survived redaction", sig=sig)
        return None
    path = fixes / f"{bid}.json"
    path.write_text(text, encoding="utf-8")
    git_sha = ((body["git"].get(srcs[0]["repo"]) or {}).get("sha") if srcs else None) or \
        (body["git"].get("autoclip") or {}).get("sha")
    conn.execute("INSERT OR REPLACE INTO fix_bundles(id,sig,stage,path,created_at,attempt,git_sha) VALUES(?,?,?,?,?,?,?)",
                 (bid, sig, stage, str(path), iso(now), attempt, git_sha))
    conn.execute("UPDATE fix_signatures SET bundle_id=? WHERE sig=?", (bid, sig))
    conn.commit()
    _prune(conn, fixes, keep=bid)
    return path


def _prune(conn: sqlite3.Connection, fixes: Path, keep: str = "") -> None:
    n = conn.execute("SELECT COUNT(*) n FROM fix_bundles").fetchone()["n"]
    if n <= MAX_BUNDLES:
        return
    protected = ",".join("?" * len(MUTING_STATUSES))
    rows = conn.execute(
        f"SELECT b.id, b.path, s.status FROM fix_bundles b LEFT JOIN fix_signatures s ON s.sig=b.sig "
        f"WHERE COALESCE(s.status,'verified') NOT IN ({protected}) AND b.id != ? "
        f"ORDER BY (COALESCE(s.status,'verified')='verified') DESC, b.created_at ASC", (*MUTING_STATUSES, keep)).fetchall()
    for r in rows:
        if n <= MAX_BUNDLES:
            break
        try:
            Path(r["path"]).unlink(missing_ok=True)
            shutil.rmtree(fixes / r["id"], ignore_errors=True)
        except OSError:
            pass
        conn.execute("DELETE FROM fix_bundles WHERE id=?", (r["id"],))
        n -= 1
    conn.commit()


# ---- capture --------------------------------------------------------------------------------------------------

def _aware(dt: datetime | None) -> datetime:
    dt = dt or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _stage_name(stage: str) -> str:
    return "render" if stage == "clip" else stage


def capture(conn: sqlite3.Connection, cfg: Any, stage: str, exc: BaseException | None = None, *,
            message: str | None = None, lane: str | None = None, context: Mapping[str, Any] | None = None,
            evidence_dir: Path | str | None = None, now: datetime | None = None) -> CaptureResult | None:
    """Record a failed stage as a signature and, when due, a redacted bundle. Never raises (H4)."""
    try:
        return _capture(conn, cfg, _stage_name(stage), exc, message, lane, context, evidence_dir, _aware(now))
    except Exception as e:  # noqa: BLE001
        try:
            log_event(cfg, STAGE, "error", "selfheal capture failed", error=repr(e))
        except Exception:
            pass
        return None


def _capture(conn: sqlite3.Connection, cfg: Any, stage: str, exc: BaseException | None, message: str | None,
             lane: str | None, context: Mapping[str, Any] | None, evidence_dir: Path | str | None,
             now: datetime) -> CaptureResult | None:
    deadline = time.monotonic() + BUDGET_S
    if not enabled(cfg):
        return None
    if stage not in sh_setting(cfg, "stages", list(DEFAULT_STAGES)):
        return None
    if exc is None and message is None:
        return None
    cls = classify(exc, message)
    if cls not in CAPTURE_CLASSES:
        return None
    ctx = dict(context or {})
    lane = lane or lane_for(stage, platform=ctx.get("platform"), source=ctx.get("source"), adapter=ctx.get("adapter"))
    msg = message if message is not None else str(exc)
    tb = exc.__traceback__ if exc is not None else None
    frame = top_frame(tb)
    err_type = type(exc).__name__ if exc is not None else "Error"
    sig = signature(stage, err_type, msg, frame)
    max_attempts = int(sh_setting(cfg, "max_attempts", 3))
    max_cycles = int(sh_setting(cfg, "max_fix_cycles", 2))
    verdict = is_verdict(msg)

    cut = iso(now - timedelta(days=DECAY_DAYS))
    conn.execute("UPDATE fix_signatures SET count=0 WHERE status='open' AND count>0 AND last_seen < ?", (cut,))
    row = conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
    want_bundle = False
    notify = False
    if row is None:
        srcs = _source_files(cfg, lane, tb)
        status = "muted" if (max_attempts <= 1 and not verdict) else "open"
        conn.execute(
            "INSERT INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,status,count,"
            "cycle,first_seen,last_seen,muted_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sig, stage, lane, display_text(err_type), normalized_safe(msg), display_text(frame), cls, srcs[0]["repo"] if srcs else "autoclip",
             status, 1, 1, iso(now), iso(now), iso(now) if status == "muted" else None))
        count, cycle = 1, 1
        want_bundle = True
        notify = status == "muted"
    else:
        count, cycle, status = int(row["count"]) + 1, int(row["cycle"]), row["status"]
        if status in MUTING_STATUSES:
            conn.execute("UPDATE fix_signatures SET count=?, last_seen=? WHERE sig=?", (count, iso(now), sig))
            conn.commit()
            return CaptureResult(sig, count, status, True, None, cls, lane)
        if verdict:  # recorded (last_seen) but never counted toward the mute
            count = int(row["count"])
            conn.execute("UPDATE fix_signatures SET last_seen=? WHERE sig=?", (iso(now), sig))
            conn.commit()
            return CaptureResult(sig, count, status, False, None, cls, lane)
        if status in ("pending_verify", "verified"):
            status, count, cycle = "regressed", 1, cycle + 1
            want_bundle = True
        elif count >= max_attempts and status in ("open", "regressed"):
            status = "needs_owner" if (status == "regressed" and cycle > max_cycles) else "muted"
            want_bundle = notify = True
        conn.execute("UPDATE fix_signatures SET status=?, count=?, cycle=?, last_seen=?, muted_at=? WHERE sig=?",
                     (status, count, cycle, iso(now), iso(now) if status in ("muted", "needs_owner") else row["muted_at"],
                      sig))
    conn.commit()
    bundle: Path | None = None
    if want_bundle:
        try:
            bundle = _write_bundle(conn, cfg, sig=sig, stage=stage, lane=lane, classification=cls, attempt=count,
                                   exc=exc, message=msg, ctx=context, evidence_dir=evidence_dir, now=now,
                                   deadline=deadline)
        except Exception as e:  # noqa: BLE001
            log_event(cfg, STAGE, "error", "selfheal bundle failed", error=repr(e), sig=sig)
    if notify:
        log_event(cfg, STAGE, "warn",
                  f"self-heal: lane {lane} stopped after {count} identical failures (sig {sig}); "
                  f"run: autoclip fixes run --sig {sig}", notify_owner=True, lane=lane, sig=sig)
    return CaptureResult(sig, count, status, status in MUTING_STATUSES, bundle, cls, lane)


# ---- lane mute, success, unmute -------------------------------------------------------------------------------

def lane_muted(conn: sqlite3.Connection, lane: str, cfg: Any = None) -> str | None:
    """Signature that mutes `lane`, else None. With `cfg`, None whenever self-heal is disabled."""
    try:
        if cfg is not None and not enabled(cfg):
            return None
        marks = ",".join("?" * len(MUTING_STATUSES))
        row = conn.execute(f"SELECT sig FROM fix_signatures WHERE lane=? AND status IN ({marks}) "
                           f"ORDER BY COALESCE(muted_at,''), sig LIMIT 1", (lane, *MUTING_STATUSES)).fetchone()
        return row["sig"] if row else None
    except Exception:
        return None


def skip_note(cfg: Any, conn: sqlite3.Connection, lane: str, sig: str, now: datetime | None = None) -> None:
    """Log 'skipping lane' at most once per hour per lane. The clock is the caller's `now` (the loop's injected time)
    and the last-logged time lives in this home's db (kv), so two homes never share a throttle."""
    t = _aware(now)
    key = f"sh:skip_logged:{lane}"
    last = db.kv_time(conn, key)
    if last is not None and 0 <= (t - _aware(last)).total_seconds() < SKIP_LOG_EVERY_S:
        return
    db.kv_set(conn, key, iso(t))
    row = conn.execute("SELECT status FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
    log_event(cfg, STAGE, "info", f"self-heal: skipping lane {lane} (sig {sig}, status {row['status'] if row else '?'})")


def record_success(conn: sqlite3.Connection, lane: str) -> None:
    """A clean run of `lane` moves its pending_verify signatures to verified. Does nothing else. Never raises."""
    try:
        rows = conn.execute("SELECT sig FROM fix_signatures WHERE lane=? AND status='pending_verify'", (lane,)).fetchall()
        if not rows:
            return
        for r in rows:
            conn.execute("UPDATE fix_signatures SET status='verified' WHERE sig=?", (r["sig"],))
            conn.execute("UPDATE fix_promotions SET verified_at=? WHERE sig=? AND verified_at IS NULL",
                         (iso(), r["sig"]))
        conn.commit()
    except Exception:
        pass


def unmute(conn: sqlite3.Connection, sig: str) -> bool:
    cur = conn.execute("UPDATE fix_signatures SET status='open', count=0, muted_at=NULL WHERE sig=?", (sig,))
    conn.commit()
    return cur.rowcount > 0


def _recorded_error_has(conn: sqlite3.Connection, sig: str, error_norm: str | None, markers: Sequence[str]) -> bool:
    if any(m in (error_norm or "").lower() for m in markers):
        return True
    for r in conn.execute("SELECT path FROM fix_bundles WHERE sig=? ORDER BY created_at DESC, rowid DESC", (sig,)):
        try:
            err = json.loads(Path(r["path"]).read_text(encoding="utf-8")).get("error") or {}
        except (OSError, ValueError, AttributeError):
            continue
        text = (str(err.get("message") or "") + "\n" + str(err.get("normalized") or "")).lower()
        if any(m in text for m in markers):
            return True
    return False


HAND_STOP_AHEAD = timedelta(hours=1)


def hand_stop(conn: sqlite3.Connection, sig: str, muted_at: str | None, now: datetime | None = None) -> bool:
    """A stop set by hand (HM1). Its `muted_at` is its own end time, dated ahead; a stop the bot sets is dated when
    it is set. A stop once seen more than an hour ahead is remembered, so it stays one up to and past its end."""
    try:
        end = datetime.fromisoformat(str(muted_at))
    except ValueError:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    key = f"remote:hand:{sig}"
    if end - now > HAND_STOP_AHEAD:
        if db.kv_get(conn, key) != muted_at:
            db.kv_set(conn, key, muted_at)
        return True
    return db.kv_get(conn, key) == muted_at


def release_verdict_mutes(conn: sqlite3.Connection, cfg: Any) -> list[str]:
    """Release muting signatures whose recorded error text is now a source verdict (status -> verified)."""
    released: list[str] = []
    try:
        marks = ",".join("?" * len(MUTING_STATUSES))
        rows = conn.execute(
            f"SELECT sig, lane, error_norm, muted_at FROM fix_signatures WHERE status IN ({marks}) "
            f"ORDER BY COALESCE(muted_at,''), sig", MUTING_STATUSES).fetchall()
        for r in rows:
            if hand_stop(conn, r["sig"], r["muted_at"]):
                continue
            if not _recorded_error_has(conn, r["sig"], r["error_norm"], (*SOURCE_VERDICT_MARKERS, NO_USABLE_CLIP_MARKER, *BRIEF_REFUSAL_MARKERS)):
                continue
            conn.execute("UPDATE fix_signatures SET status='verified' WHERE sig=?", (r["sig"],))
            conn.commit()
            released.append(r["sig"])
            log_event(cfg, STAGE, "info", "lane unmuted: failure is now a source verdict",
                      sig=r["sig"], lane=r["lane"])
    except Exception:  # noqa: BLE001
        pass
    return released


def resolve_sig(conn: sqlite3.Connection, prefix: str) -> str:
    p = (prefix or "").strip().lower()
    if len(p) < 6 or not re.fullmatch(r"[0-9a-f]+", p):
        raise ValueError(f"fix id {prefix!r} must be at least 6 hex characters")
    rows = [r["sig"] for r in conn.execute("SELECT sig FROM fix_signatures WHERE sig LIKE ? ORDER BY sig", (p + "%",))]
    if not rows:
        raise KeyError(f"unknown fix id {prefix}")
    if len(rows) > 1:
        raise ValueError(f"ambiguous fix id {prefix} (matches {', '.join(rows)})")
    return rows[0]


# ---- sync (pickup of promoted fixes) ------------------------------------------------------------------------

def _needs_you(cfg: Any, msg: str, **fields: Any) -> None:
    log_event(cfg, STAGE, "warn", msg, notify_owner=True, **fields)


def sync_repos(cfg: Any, conn: sqlite3.Connection | None = None, *, git: GitRunner | None = None,
               respect_disable: bool = True) -> list[dict[str, Any]]:
    """Fetch and fast-forward each configured repo from its private remote, then mark promotions picked up.
    Never raises, never resets, stashes or force merges (4.12)."""
    try:
        if respect_disable and (os.environ.get("AUTOCLIP_NO_SYNC") == "1" or not sh_setting(cfg, "sync_on_start", True)):
            return []
        return _sync(cfg, conn, git)
    except Exception as e:  # noqa: BLE001
        try:
            log_event(cfg, STAGE, "error", "selfheal sync failed", error=repr(e))
        except Exception:
            pass
        return []


def configured_repo_names(cfg: Any) -> set[str]:
    """Repo names a bundle's source_files may point at: the two built in names plus any this home configures."""
    raw = _sh(cfg).get("repos")
    return {"autoclip", "publikclip"} | ({str(k) for k in raw} if isinstance(raw, dict) else set())


def _repo_configured(cfg: Any, name: str) -> bool:
    """The autoclip repo is the running code itself. Any other repo is synced only when this home names it (a
    settings.selfheal.repos entry, settings.publikclip_repo or PUBLIKCLIP_REPO), never through a default path."""
    if name == "autoclip":
        return True
    raw = _sh(cfg).get("repos")
    if isinstance(raw, dict) and isinstance(raw.get(name), dict):
        return True
    settings = getattr(cfg, "settings", None) or {}
    return bool(os.environ.get("PUBLIKCLIP_REPO")) or (name == "publikclip" and "publikclip_repo" in settings)


def _head(git: Any, root: Path) -> str | None:
    try:
        cp = _g(git, ["rev-parse", "HEAD"], root, 20)
    except Exception:
        return None
    return _out(cp) if _ok(cp) and _out(cp) else None


def _is_ancestor(git: Any, root: Path, a: str, b: str) -> bool:
    try:
        return _ok(_g(git, ["merge-base", "--is-ancestor", a, b], root, 30))
    except Exception:
        return False


def _sync(cfg: Any, conn: sqlite3.Connection | None, git: Any) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    prefixes = private_prefixes(cfg)
    for name, rs in repo_settings(cfg, conn, git).items():
        root: Path = rs["root"]
        res: dict[str, Any] = {"repo": name, "action": "skipped", "from_sha": None, "to_sha": None, "reason": "",
                               "picked_up": []}
        results.append(res)
        if not _repo_configured(cfg, name):
            res["reason"] = "not configured in this home"
            continue
        try:
            inside = root.is_dir() and _ok(_g(git, ["rev-parse", "--is-inside-work-tree"], root, 20))
        except Exception:
            inside = False
        if not inside:
            res["reason"] = "not a git repo"
            continue
        head0 = _head(git, root)
        res["from_sha"] = res["to_sha"] = head0
        base = rs["base_branch"]
        remote = resolve_sync_remote(root, rs["push_remote"], git, prefixes)
        if remote is None:
            res["reason"] = f"no allowlisted private remote (configured: {rs['push_remote']})"
        else:
            _sync_one(cfg, git, root, remote, base, res)
        if conn is not None:
            res["picked_up"] = _pickup(cfg, conn, git, root, name)
        if res["action"] == "skipped" and res["reason"]:
            log_event(cfg, STAGE, "info", f"selfheal sync {name}: skipped, {res['reason']}")
    return results


def _sync_one(cfg: Any, git: Any, root: Path, remote: str, base: str, res: dict[str, Any]) -> None:
    try:
        fetch = _g(git, ["fetch", remote, base], root, 60)
    except Exception as e:  # noqa: BLE001  (offline or timeout)
        res["action"], res["reason"] = "error", f"fetch failed: {type(e).__name__}"
        log_event(cfg, STAGE, "warn", f"selfheal sync {res['repo']}: fetch failed, loop starts on current code")
        return
    if not _ok(fetch):
        res["action"], res["reason"] = "error", f"fetch failed: {(getattr(fetch, 'stderr', '') or '').strip()[:160]}"
        log_event(cfg, STAGE, "warn", f"selfheal sync {res['repo']}: fetch failed, loop starts on current code")
        return
    cur = _out(_g(git, ["rev-parse", "--abbrev-ref", "HEAD"], root, 20))
    dirty = _out(_g(git, ["status", "--porcelain"], root, 30))
    if cur != base or dirty:
        res["reason"] = "not pulling: local changes" if dirty else f"not pulling: checkout is on {cur}, not {base}"
        _needs_you(cfg, f"self-heal: {res['repo']} {res['reason']}")
        return
    head = _head(git, root)
    theirs_cp = _g(git, ["rev-parse", f"{remote}/{base}"], root, 20)
    theirs = _out(theirs_cp) if _ok(theirs_cp) else None
    if not head or not theirs:
        res["reason"] = "cannot read heads"
        return
    if head == theirs or _is_ancestor(git, root, theirs, head):
        res["action"] = "up_to_date"
        return
    if not _is_ancestor(git, root, head, theirs):
        res["reason"] = "not pulling: local and remote diverged"
        _needs_you(cfg, f"self-heal: {res['repo']} {res['reason']}")
        return
    merge = _g(git, ["merge", "--ff-only", f"{remote}/{base}"], root, 120)
    if not _ok(merge):
        res["action"], res["reason"] = "error", f"merge failed: {(getattr(merge, 'stderr', '') or '').strip()[:160]}"
        return
    res["action"], res["to_sha"] = "updated", _head(git, root) or theirs


def _pickup(cfg: Any, conn: sqlite3.Connection, git: Any, root: Path, repo: str) -> list[str]:
    done: list[str] = []
    head = _head(git, root)
    if not head:
        return done
    rows = conn.execute("SELECT id, sig, merged_sha, attempt_id FROM fix_promotions WHERE repo=? AND "
                        "picked_up_at IS NULL ORDER BY id", (repo,)).fetchall()
    for r in rows:
        if r["merged_sha"] != head and not _is_ancestor(git, root, r["merged_sha"], head):
            continue
        if not _carries_trailer(conn, git, root, r["sig"], r["merged_sha"], head):
            continue  # a recorded sha proves nothing (imported or edited rows) unless that commit is this fix's
        stop = conn.execute("SELECT muted_at FROM fix_signatures WHERE sig=?", (r["sig"],)).fetchone()
        if stop is not None and hand_stop(conn, r["sig"], stop["muted_at"]):
            continue  # picked up once the hand stop is over
        conn.execute("UPDATE fix_promotions SET picked_up_at=?, picked_up_sha=? WHERE id=?", (iso(), head, r["id"]))
        sg = conn.execute("SELECT lane, status FROM fix_signatures WHERE sig=?", (r["sig"],)).fetchone()
        if sg is not None and sg["status"] == "promoted":
            conn.execute("UPDATE fix_signatures SET status='pending_verify' WHERE sig=?", (r["sig"],))
        conn.commit()
        done.append(r["sig"])
        log_event(cfg, STAGE, "info", f"self-heal: picked up fix {r['sig']}, lane {sg['lane'] if sg else '?'} "
                  f"unmuted, waiting for a first success")
    done.extend(_pickup_by_trailer(cfg, conn, git, root, repo, head, set(done)))
    return done


def _carries_trailer(conn: sqlite3.Connection, git: Any, root: Path, sig: str, merged: str, head: str) -> bool:
    """True when the commit `merged`, or a commit between the signature's first_seen and HEAD, has `[sig <id>]` in its
    message. An imported bundle's merged_sha is data from outside, so it only counts with the fix's own trailer."""
    needle = f"[sig {sig}]"
    try:
        cp = _g(git, ["show", "-s", "--format=%B", merged], root, 30)
        if _ok(cp) and needle in (_out(cp) or ""):
            return True
        row = conn.execute("SELECT first_seen FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
        since = (row["first_seen"] if row else None) or "1970-01-01T00:00:00+00:00"
        cp = _g(git, ["log", "-n", "1", "--fixed-strings", f"--grep={needle}", "--format=%H", f"--since={since}", head],
                root, 60)
        return _ok(cp) and bool(re.fullmatch(r"[0-9a-f]{40}", (_out(cp).splitlines() or [""])[0].strip()))
    except Exception:  # noqa: BLE001
        return False


def _pickup_by_trailer(cfg: Any, conn: sqlite3.Connection, git: Any, root: Path, repo: str, head: str,
                       already: set[str]) -> list[str]:
    """A fix promoted on ANOTHER machine leaves no fix_promotions row here. Its commit carries `[sig <id>]` in the
    message, so a promoted or muted signature of this repo whose trailer is in HEAD's history (a commit made after the
    signature was muted) counts as picked up: a promotion row is written and the lane unmutes (pending_verify)."""
    done: list[str] = []
    rows = conn.execute("SELECT sig, lane, first_seen, muted_at FROM fix_signatures WHERE status IN ('promoted','muted') "
                        "AND repo=? ORDER BY first_seen LIMIT 50", (repo,)).fetchall()
    for r in rows:
        if r["sig"] in already or hand_stop(conn, r["sig"], r["muted_at"]):
            continue
        since = r["muted_at"] or r["first_seen"]
        try:
            cp = _g(git, ["log", "-n", "1", "--fixed-strings", f"--grep=[sig {r['sig']}]", "--format=%H",
                          f"--since={since}", head], root, 60)
        except Exception:
            continue
        sha = _out(cp).splitlines()[0].strip() if _ok(cp) and _out(cp) else ""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            continue
        conn.execute("INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at,"
                     "picked_up_at,picked_up_sha) VALUES(?,?,?,?,?,?,?,?,?)",
                     (r["sig"], 0, repo, "", sha, 1, iso(), iso(), head))
        conn.execute("UPDATE fix_signatures SET status='pending_verify' WHERE sig=?", (r["sig"],))
        conn.commit()
        done.append(r["sig"])
        log_event(cfg, STAGE, "info", f"self-heal: picked up fix {r['sig']} promoted elsewhere, lane {r['lane']} "
                  f"unmuted, waiting for a first success")
    return done
