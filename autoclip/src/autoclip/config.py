"""Configuration: AUTOCLIP_HOME layout, accounts.yaml, tunables.

Layout under AUTOCLIP_HOME (default ~/.autoclip):
  state.db, accounts.yaml, PAUSE, logs/, profiles/<account_id>/, evidence/
Heavy data (sources/, clips/, clip_jobs/) lives under data_dir: AUTOCLIP_DATA, else `settings.data_dir`
in accounts.yaml, else AUTOCLIP_HOME itself.
"""

from __future__ import annotations

import json
import os
import re
import threading
from copy import copy
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

DEADLINE: date | None = None  # no cash-out date unless the user sets settings.deadline
START_DATE = date(2026, 11, 25)
TARGET_USD = 334.0
# The ONE banned-hashtag list (lowercase, with #). clip.py and post/captions.py import it; do not copy it elsewhere.
BANNED_HASHTAGS = frozenset({"#fyp", "#reels", "#explore", "#foryou", "#foryoupage", "#viral"})
DISCLOSURE_TAGS = frozenset({"#ad", "#advertisement", "#sponsored"})  # three ways to say the same thing: one is enough
BOT_WORK_MARKER = ".autoclip-work-owner"
LLM_ENGINES = ("publik", "claude", "gemini", "ollama")  # the choices the app offers
GEMINI_CLI = "gemini-cli"  # set by hand in accounts.yaml on a computer with a signed-in Gemini CLI
BLOCKING_EVENTS = ("challenge", "captcha", "login_required", "action_block")


@dataclass
class Account:
    id: str
    platform: str  # instagram | youtube | tiktok
    profile_dir: Path
    niche: str = ""
    handle: str = ""
    created_at: date | None = None
    active_hours: str = "09:00-23:00"  # local time, "HH:MM-HH:MM"
    caps: dict[str, Any] = field(default_factory=dict)  # daily_cap, min_gap_minutes
    proxy: str | None = None
    warmup_until: date | None = None
    active: bool = True
    posting: bool = True
    only_campaigns: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)
    schedule_start: date | None = None  # day 1 of the posting schedule (autoclip.post.schedule); None: platform ramps
    paid_per_day: int = 2  # with schedule_start: paid posts a day from day 6 on, 1 or 2
    only_creator: str = ""  # warm-ups of this creator only (PS9); accounts pinned by only_campaigns are matched by name
    channel_id: str | None = None  # youtube: the UC... id Studio must be on before an upload (None: not checked)
    platform_user_id: str | None = None  # stable platform user id when the page gives one (AC2)

    def age_days(self, today: date | None = None) -> int | None:
        if self.created_at is None:
            return None
        return ((today or date.today()) - self.created_at).days

    def in_active_hours(self, now: datetime | None = None, tz: Any = None) -> bool:
        """True when the time of day in `tz` (default: machine local) falls inside active_hours.
        Bad strings mean always active."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is not None:
            now = now.astimezone(tz)
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(self.active_hours or ""))
        if not m:
            return True
        start = dtime(int(m[1]) % 24, int(m[2]))
        end = dtime(int(m[3]) % 24, int(m[4]))
        t = now.time()
        if start <= end:
            return start <= t <= end
        return t >= start or t <= end  # window crosses midnight


def _default_repo() -> Path:
    """Where the publikclip pipeline lives when PUBLIKCLIP_REPO and settings do not say.

    Inside the publikclip repo (autoclip/ next to pipeline/) that is the repo root, three
    levels above this file (src/autoclip/config.py -> autoclip/ -> repo root). Otherwise
    fall back to ~/publikclip.
    """
    root = Path(__file__).resolve().parents[3]
    if (root / "pipeline").is_dir():
        return root
    return Path.home() / "publikclip"


@dataclass
class Config:
    home: Path
    accounts: list[Account] = field(default_factory=list)
    publikclip_repo: Path = field(default_factory=lambda: _default_repo())
    llm_mode: str = "claude"  # claude | gemini | publik | ollama
    deadline: date | None = DEADLINE
    start_date: date = START_DATE
    target_usd: float = TARGET_USD
    # tunables (override under `settings:` in accounts.yaml)
    scout_every_h: float = 6.0
    track_every_h: float = 6.0
    tick_seconds: float = 30.0
    clip_buffer: int = 8  # stop clipping when this many unposted clips are ready
    top_n_campaigns: int = 5
    min_gap_between_posts_min: float = 15.0  # machine-wide
    digest_hour: int = 20  # local hour at which the daily digest is written
    block_hours: float = 48.0
    profile_lock_timeout_s: float = 900.0  # wait for a Chrome profile dir held by another session or a running Chrome
    settings: dict[str, Any] = field(default_factory=dict)
    # storage (autoclip.janitor): where heavy data lives and when it is deleted
    data_dir: Path | None = None  # None means home (resolved in __post_init__)
    min_free_gb: float = 15.0  # below this the loop pauses fetch and clip work
    clip_retention_h: float = 6.0  # a posted clip file is kept this long after it was published
    job_retention_h: float = 24.0  # a publikclip job dir is kept this long after its newest file changed
    janitor_every_min: float = 30.0
    update_check_min: float = 10.0  # loop self-update: fetch both repos this often (0 disables)
    log_max_mb: float = 50.0  # logs/*.jsonl larger than this is rotated to .jsonl.1
    publikclip_home: Path | None = None  # None: publikclip job dirs are never touched
    keep_editable: bool = True  # keep job folder & source video of unposted, undropped, non-expired clips
    editable_max_gb: float = 20.0  # total GB cap (decimal GB) for kept editable job folders + their source videos
    watchdog: bool = True  # remote desk (autoclip.remote): start the loop when no loop process is alive
    overlay_exe: str = ""  # remote desk: start_overlay action
    like_fx_enabled: bool = False  # finishing like-reminder overlay, off by default
    like_fx_trial_limit: int = 5  # max posts carrying like_fx in the trial (LF4)
    like_fx_timing: str = "end"  # "end" | "mid" | "alternate"

    _loaded_from_home: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.data_dir is None:
            self.data_dir = self.home

    # paths
    @property
    def db_path(self) -> Path:
        return self.home / "state.db"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def sfx_dir(self) -> Path:
        return self.home / "sfx"

    @property
    def like_fx_sound_path(self) -> Path:
        return self.sfx_dir / "like.mp3"

    @property
    def sources_dir(self) -> Path:
        return self.data_dir / "sources"

    @property
    def clips_dir(self) -> Path:
        return self.data_dir / "clips"

    @property
    def clip_jobs_dir(self) -> Path:
        return self.data_dir / "clip_jobs"

    @property
    def profiles_dir(self) -> Path:
        return self.home / "profiles"

    @property
    def evidence_dir(self) -> Path:
        return self.home / "evidence"

    @property
    def appeals_dir(self) -> Path:
        return self.home / "appeals"

    @property
    def logos_dir(self) -> Path:
        return self.home / "logos"

    @property
    def pause_file(self) -> Path:
        return self.home / "PAUSE"

    @property
    def accounts_file(self) -> Path:
        return self.home / "accounts.yaml"

    @property
    def viral_seeds_file(self) -> Path:
        return self.data_dir / "viral_seeds.json"

    @property
    def paused(self) -> bool:
        return self.pause_file.exists()

    def ensure_dirs(self) -> None:
        for p in (self.home, self.data_dir, self.logs_dir, self.sources_dir, self.clips_dir, self.clip_jobs_dir,
                  self.profiles_dir, self.evidence_dir):
            p.mkdir(parents=True, exist_ok=True)

    def with_current_accounts(self) -> Config:
        """Read account rows again while preserving the caller's other runtime settings."""
        if not self._loaded_from_home and not self.accounts_file.is_file():
            return self
        current = copy(self)
        current.accounts = load(self.home).accounts
        return current

    def account(self, account_id: str) -> Account | None:
        for a in self.accounts:
            if a.id == account_id:
                return a
        return None

    def active_accounts(self) -> list[Account]:
        return [a for a in self.accounts if a.active]


def _date(v: Any) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _first_day(connected: Any) -> date | None:
    """An account connected in the app is not new on its platform: it may post from that day on, at the slow
    pace of a new account (CA1). The days without any post are for accounts with a known creation date."""
    day = _date(connected)
    return day - timedelta(days=3) if day else None


def _schedule_start(v: Any) -> date | None:
    """A value that is no date must not fall back to unscheduled pacing (paid posts on day 1): it never starts."""
    return None if v in (None, "") else _date(v) or date.max


def _hhmm(v: Any) -> str:
    """Active-hours endpoint: an int hour (9), a float hour (9.5), or an "HH:MM" string."""
    if isinstance(v, str):
        return v if ":" in v else f"{int(v):02d}:00"
    h = float(v)
    return f"{int(h):02d}:{int(round((h - int(h)) * 60)):02d}"


def _parse_bool(v: Any, default: bool = True) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    low = str(v).strip().lower()
    if low in ("0", "false", "no", "off"):
        return False
    if low in ("1", "true", "yes", "on"):
        return True
    return default


def _parse_only_campaigns(raw: Any) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, (list, tuple, set)) else []
    return tuple(s for item in items if item is not None and (s := str(item).strip()))


def _parse_account(d: dict[str, Any], home: Path, settings: dict[str, Any] | None = None) -> Account:
    aid = str(d["id"])
    pdir = Path(str(d.get("profile_dir") or (home / "profiles" / aid))).expanduser()
    if not pdir.is_absolute():
        pdir = home / pdir
    caps = dict(d.get("caps") or {})
    for k in ("daily_cap", "min_gap_minutes"):
        if k in d and k not in caps:
            caps[k] = d[k]
    s = settings if isinstance(settings, dict) else {}
    default_hours = s.get("active_hours") if s.get("active_hours") not in (None, "") else "09:00-23:00"
    hours = d.get("active_hours", default_hours)
    if isinstance(hours, (list, tuple)) and len(hours) == 2:
        hours = "-".join(_hhmm(h) for h in hours)
    raw_ppd = d.get("paid_per_day")
    if raw_ppd in (None, ""):
        raw_ppd = s.get("paid_per_day")
    paid_per_day = 2 if raw_ppd in (None, "") or str(raw_ppd).strip() == "2" else 1
    return Account(
        id=aid,
        platform=str(d.get("platform", "")).lower(),
        profile_dir=pdir,
        niche=str(d.get("niche", "") or ""),
        handle=str(d.get("handle", "") or ""),
        created_at=_date(d.get("created_at")) or _first_day(d.get("connected_at")),
        active_hours=str(hours),
        caps=caps,
        proxy=d.get("proxy") or None,
        warmup_until=_date(d.get("warmup_until")),
        active=_parse_bool(d.get("active"), True),
        posting=_parse_bool(d.get("posting"), True),
        only_campaigns=_parse_only_campaigns(d.get("only_campaigns")),
        raw=d,
        schedule_start=_schedule_start(d.get("schedule_start")),
        paid_per_day=paid_per_day,
        only_creator=str(d.get("only_creator") or "").strip(),
        channel_id=str(d.get("channel_id") or "").strip() or None,
        platform_user_id=str(d.get("platform_user_id") or "").strip() or None,
    )


def _expand_path(v: Any) -> Path:
    return Path(os.path.expandvars(str(v))).expanduser()


class _AccountsYamlLoader(yaml.SafeLoader):
    def resolve(self, kind: type, value: Any, implicit: Any) -> str:
        # PyYAML recognizes bare "off" as a Boolean in YAML 1.1.
        paths = self.resolver_exact_paths
        if kind is yaml.ScalarNode and value.lower() == "off" and paths:
            if yaml.ScalarNode in paths[-1]:
                return "tag:yaml.org,2002:str"
        return super().resolve(kind, value, implicit)


_AccountsYamlLoader.add_path_resolver("tag:yaml.org,2002:str", ["settings", "appeals", "mode"], yaml.ScalarNode)


def load_accounts_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_AccountsYamlLoader)


def configured_llm(settings: dict[str, Any]) -> str | None:
    # The old app wrote llm_engine when changing the existing worker default.
    for value in (os.environ.get("AUTOCLIP_LLM"), settings.get("llm_engine"), settings.get("llm")):
        engine = str(value or "").strip().lower()
        if engine in LLM_ENGINES or engine == GEMINI_CLI:
            return engine
    return None


def load(home: str | Path | None = None) -> Config:
    """Build a Config from the environment and $AUTOCLIP_HOME/accounts.yaml."""
    home_p = Path(home or os.environ.get("AUTOCLIP_HOME") or (Path.home() / ".autoclip")).expanduser()
    cfg = Config(home=home_p)
    cfg._loaded_from_home = True
    repo = os.environ.get("PUBLIKCLIP_REPO")
    if repo:
        cfg.publikclip_repo = Path(repo).expanduser()
    cfg.llm_mode = os.environ.get("AUTOCLIP_LLM", cfg.llm_mode)
    env_data = os.environ.get("AUTOCLIP_DATA")
    if env_data:
        cfg.data_dir = _expand_path(env_data)
    env_pk_home = os.environ.get("PUBLIKCLIP_HOME")

    f = cfg.accounts_file
    if f.exists():
        data = load_accounts_yaml(f.read_text(encoding="utf-8")) or {}
        if isinstance(data, list):
            data = {"accounts": data}
        settings = data.get("settings") or {}
        cfg.settings = dict(settings)
        for key in ("scout_every_h", "track_every_h", "tick_seconds", "min_gap_between_posts_min", "block_hours", "profile_lock_timeout_s"):
            if key in settings:
                setattr(cfg, key, float(settings[key]))
        for key in ("min_free_gb", "clip_retention_h", "job_retention_h", "janitor_every_min", "log_max_mb", "update_check_min"):
            if key in settings:
                try:
                    setattr(cfg, key, float(settings[key]))
                except (TypeError, ValueError):
                    pass  # a bad value keeps the default
        if "watchdog" in settings:
            wd = settings["watchdog"]
            cfg.watchdog = wd if isinstance(wd, bool) else str(wd).strip().lower() not in ("0", "false", "no", "off")
        clips_cfg = settings.get("clips") if isinstance(settings.get("clips"), dict) else {}
        if "keep_editable" in clips_cfg:
            cfg.keep_editable = _parse_bool(clips_cfg.get("keep_editable"), True)
        elif "keep_editable" in settings:
            cfg.keep_editable = _parse_bool(settings.get("keep_editable"), True)
        raw_emax = clips_cfg.get("editable_max_gb") if "editable_max_gb" in clips_cfg else settings.get("editable_max_gb")
        if raw_emax is not None:
            try:
                val_emax = float(raw_emax)
                if val_emax >= 0.0:
                    cfg.editable_max_gb = val_emax
            except (TypeError, ValueError):
                pass  # a bad value keeps the default
        if "overlay_exe" in settings:
            cfg.overlay_exe = "" if settings["overlay_exe"] is None else str(settings["overlay_exe"])
        like_fx_cfg = settings.get("like_fx") if isinstance(settings.get("like_fx"), dict) else {}
        raw_lfx_en = like_fx_cfg.get("enabled") if "enabled" in like_fx_cfg else settings.get("like_fx_enabled")
        if raw_lfx_en is not None:
            cfg.like_fx_enabled = _parse_bool(raw_lfx_en, False)
        raw_lfx_lim = like_fx_cfg.get("trial_limit") if "trial_limit" in like_fx_cfg else settings.get("like_fx_trial_limit")
        if raw_lfx_lim is not None:
            try:
                val_lim = int(raw_lfx_lim)
                if val_lim >= 0:
                    cfg.like_fx_trial_limit = val_lim
            except (TypeError, ValueError):
                pass
        raw_lfx_timing = like_fx_cfg.get("timing") if "timing" in like_fx_cfg else settings.get("like_fx_timing")
        if raw_lfx_timing is not None:
            t_val = str(raw_lfx_timing).strip().lower()
            if t_val in ("end", "mid", "alternate"):
                cfg.like_fx_timing = t_val
        if not env_data and settings.get("data_dir"):
            cfg.data_dir = _expand_path(settings["data_dir"])
        if settings.get("publikclip_home"):
            cfg.publikclip_home = _expand_path(settings["publikclip_home"])
        for key in ("clip_buffer", "top_n_campaigns", "digest_hour"):
            if key in settings:
                setattr(cfg, key, int(settings[key]))
        cfg.llm_mode = configured_llm(cfg.settings) or cfg.llm_mode
        if "publikclip_repo" in settings and not repo:
            cfg.publikclip_repo = Path(os.path.expandvars(str(settings["publikclip_repo"]))).expanduser()
        if "target_usd" in settings:
            cfg.target_usd = float(settings["target_usd"])
        if "deadline" in settings:
            cfg.deadline = _date(settings["deadline"]) or cfg.deadline
        for a in data.get("accounts") or []:
            if isinstance(a, dict) and a.get("id"):
                cfg.accounts.append(_parse_account(a, home_p, settings))
    if cfg.publikclip_home is None and env_pk_home:
        cfg.publikclip_home = _expand_path(env_pk_home)
    return cfg


def resolve_publikclip_home(cfg: Config) -> Path:
    """Read-only resolution of PUBLIKCLIP_HOME for inspecting job folders (`clip-job`, `status`, `use_edit`)."""
    v: Any = getattr(cfg, "publikclip_home", None)
    if not v:
        v = (getattr(cfg, "settings", None) or {}).get("publikclip_home")
    if not v:
        v = os.environ.get("PUBLIKCLIP_HOME")
    if v:
        return _expand_path(v)
    return Path.home() / ".publikclip"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now_utc()).astimezone(timezone.utc).isoformat(timespec="seconds")


_LOG_WRITE_LOCK = threading.Lock()
_WIN_LOG_LOCK_OFFSET = 0x7FFF0000


def _append_jsonl_line(path: Path, payload: bytes) -> None:
    """Atomically append one pre-encoded UTF-8 JSONL line without interleaving across threads or processes."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    with _LOG_WRITE_LOCK:
        fd = os.open(path, flags, 0o666)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, _WIN_LOG_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                locked = True
                os.lseek(fd, 0, os.SEEK_END)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write to jsonl log")
                view = view[written:]
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, _WIN_LOG_LOCK_OFFSET, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def log_event(cfg: Config, stage: str, level: str = "info", msg: str = "", **fields: Any) -> None:
    """Append one JSON line to logs/<stage>.jsonl atomically. Never raises."""
    try:
        cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        rec = {"ts": iso(), "stage": stage, "level": level, "msg": msg, **fields}
        payload = (json.dumps(rec, default=str) + "\n").encode("utf-8")
        _append_jsonl_line(cfg.logs_dir / f"{stage}.jsonl", payload)
    except Exception:
        pass
    if fields.get("notify_owner"):  # needs-you.md line + rate limited desktop toast (autoclip/notify.py)
        try:
            from . import notify

            notify.owner_event(cfg, stage, msg, fields)
        except Exception:
            pass


_VIRAL_SEEDS_META_KEYS = frozenset({"seeds", "priority_urls", "deprioritized_campaigns", "campaign_priority_overrides"})


@dataclass
class ViralSeeds:
    """Priority viral seed URLs and optional campaign scheduling overrides from `<data_dir>/viral_seeds.json`."""
    seeds: dict[str, list[str]] = field(default_factory=dict)
    deprioritized_campaigns: set[str] = field(default_factory=set)
    campaign_priority_overrides: dict[str, float] = field(default_factory=dict)

    def urls_for(self, campaign_id: str) -> list[str]:
        return list(self.seeds.get(campaign_id, []))


def _extract_seed_urls(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            u = item.strip()
        elif isinstance(item, dict):
            u = str(item.get("url") or "").strip()
        else:
            u = ""
        if u and u not in out:
            out.append(u)
    return out


def load_viral_seeds(cfg: Any) -> ViralSeeds:
    """Read `viral_seeds.json` from `<cfg.data_dir>` or `<cfg.home>` cleanly (cross-platform). Missing or malformed files yield empty defaults."""
    candidates: list[Path] = []
    for attr in ("data_dir", "home"):
        d = getattr(cfg, attr, None)
        if d is not None:
            p = Path(d) / "viral_seeds.json"
            if p not in candidates:
                candidates.append(p)
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        return ViralSeeds()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ViralSeeds()
    if not isinstance(raw, dict):
        return ViralSeeds()
    seeds: dict[str, list[str]] = {}
    for container_key in ("priority_urls", "seeds"):
        nested = raw.get(container_key)
        if isinstance(nested, dict):
            for cid, urls in nested.items():
                cleaned = _extract_seed_urls(urls)
                if cid and cleaned:
                    existing = seeds.setdefault(str(cid), [])
                    for u in cleaned:
                        if u not in existing:
                            existing.append(u)
    for k, v in raw.items():
        if k in _VIRAL_SEEDS_META_KEYS:
            continue
        cleaned = _extract_seed_urls(v)
        if cleaned:
            existing = seeds.setdefault(str(k), [])
            for u in cleaned:
                if u not in existing:
                    existing.append(u)
    depri_raw = raw.get("deprioritized_campaigns") or []
    depri = {str(x).strip() for x in depri_raw if str(x).strip()} if isinstance(depri_raw, list) else set()
    overrides: dict[str, float] = {}
    ov_raw = raw.get("campaign_priority_overrides")
    if isinstance(ov_raw, dict):
        for cid, val in ov_raw.items():
            try:
                overrides[str(cid)] = float(val)
            except (TypeError, ValueError):
                continue
    return ViralSeeds(seeds=seeds, deprioritized_campaigns=depri, campaign_priority_overrides=overrides)
