"""Layer A of the self-improving layer: learn from results (docs/SELF_IMPROVE.md section 3).

Reads posts, clips, campaigns, submissions, metrics and account_events (read only), keeps a small Beta posterior
per dimension in state.db and nudges four choices: campaign pick order, clip length mix, hook style mix and caption
preset mix. Posting hour is learned and reported but advisory only. No LLM, no sleep: pure arithmetic and a seeded
RNG. Every change is one plain "Learning: ..." line in `learn_changes`, shown in the daily digest.

Hard rules (spec section 1): this module never touches pacing, gates, caps or blocks. The loop only reads
`learn_policy` (`campaign_multiplier`, `adjusted_score`, `option_overrides`); with learning off, cold, reset or
erroring every helper returns exactly what the code returned before learning existed.
"""

from __future__ import annotations

import json
import math
import random
import sqlite3
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Mapping, Sequence

from . import db
from .config import BLOCKING_EVENTS, Config, iso, log_event
from .types import Campaign

STAGE = "learn"

DIMENSIONS = ("campaign_group", "length_bucket", "hook_archetype", "caption_preset", "hour_block")
APPLIED_DIMENSIONS = ("campaign_group", "length_bucket", "hook_archetype", "caption_preset")
ALLOWED_OPTION_KEYS = frozenset({"bucket_weights", "caption_presets", "hook_archetypes"})

LENGTH_BUCKETS = ("15-25", "25-45", "45-75")
BUCKET_PRIOR_WEIGHTS = {"15-25": 2.0, "25-45": 3.0, "45-75": 1.0}
BUCKET_TOTAL = 6.0
HOOK_ARCHETYPES = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")
CAPTION_PRESETS = ("classic", "beast", "hormozi", "minimal", "karaoke-pop")
HOUR_BLOCKS = ("night", "morning", "afternoon", "evening")
HOUR_LABELS = {"night": "22:00 to 05:59", "morning": "06:00 to 11:59", "afternoon": "12:00 to 16:59",
               "evening": "17:00 to 21:59"}

K0 = 5.0
POOL_CLAMP = (0.02, 0.98)
FINAL_AFTER_DAYS = 14
BLOCK_WINDOW_H = 24
ELIGIBLE_SUBMISSION = ("submitted", "approved", "paid", "rejected")
HOUR_P_MIN = 0.80
HOUR_N_MIN = 40
LINE_MAX = 240
EM = chr(0x2014)

DEFAULTS: dict[str, Any] = {
    "enabled": True, "settle_hours": 72.0, "min_settled_posts": 20, "min_arm_n": 3, "min_group_n": 5,
    "reward_ref_usd": 5.0, "explore": 0.5, "mult_min": 0.8, "mult_max": 1.25, "pool_size": 12,
    "change_min_delta": 0.05,
}

_WARNED: set[str] = set()  # one warning per key per process
# campaign_multiplier and adjusted_score have no cfg argument. The settings switch reaches them through the home the db
# file lives in (accounts.yaml, re-read when its mtime changes) and through the last answer `enabled(conn, cfg)` gave
# for that db FILE (an in-process dict keyed by the file path, never by the connection). Nothing is written to the db:
# a disabled learn layer leaves the database untouched.
_OFF_BY_DB: dict[str, bool] = {}
_HOME_YAML: dict[str, tuple[int, bool]] = {}  # yaml path -> (mtime_ns, learn.enabled is false)


# ---- pure helpers -----------------------------------------------------------------------------------

def hour_block(local_dt: datetime) -> str:
    """Block name for a datetime already in the pacing zone. Each block includes its start minute, not its end."""
    h = local_dt.hour
    if 6 <= h < 12:
        return "morning"
    if 12 <= h < 17:
        return "afternoon"
    if 17 <= h < 22:
        return "evening"
    return "night"


def campaign_group(c: Campaign) -> str:
    from .scout.scoring import payout_type  # read only helper; imported lazily to keep this module light

    return f"{c.source}:{payout_type(c)}".lower()


def length_bucket_of(duration_s: float) -> str:
    """Same cut points as track._bucket."""
    d = float(duration_s or 0.0)
    return "15-25" if d < 25 else "25-45" if d < 45 else "45-75"


def post_reward(value_usd: float, blocked_after: bool, ref_usd: float = 5.0) -> float:
    if ref_usd <= 0:
        raise ValueError("ref_usd must be positive")
    if blocked_after:
        return 0.0
    try:
        v = float(value_usd)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v) or v < 0:
        return 0.0
    return min(1.0, max(0.0, v / ref_usd))


def obs_weight(age_days: float, blocked_after: bool, half_life_days: float = 14.0) -> float:
    return 0.5 ** (max(float(age_days), 0.0) / half_life_days) * (2.0 if blocked_after else 1.0)


def posterior(obs: Sequence[tuple[float, float]], prior_mean: float, k0: float = K0) -> tuple[float, float]:
    """(alpha, beta) for one arm from (reward, weight) observations, prior centred on `prior_mean`."""
    alpha = k0 * prior_mean
    beta = k0 * (1.0 - prior_mean)
    for r, w in obs:
        alpha += w * r
        beta += w * (1.0 - r)
    return alpha, beta


def p_best(posteriors: Mapping[str, tuple[float, float]], seed: str, draws: int = 4000) -> dict[str, float]:
    """Probability each arm is best: Thompson sampling used as probability matching. Deterministic for a seed."""
    if not posteriors:
        return {}
    for name, (a, b) in posteriors.items():
        if not (a > 0 and b > 0) or not math.isfinite(a) or not math.isfinite(b):
            raise ValueError(f"posterior of {name!r} needs alpha and beta > 0, got ({a}, {b})")
    arms = sorted(posteriors)
    if len(arms) == 1:
        return {arms[0]: 1.0}
    rng = random.Random(seed)
    wins = {a: 0 for a in arms}
    for _ in range(draws):
        best, best_v = arms[0], -1.0
        for a in arms:
            alpha, beta = posteriors[a]
            v = rng.betavariate(alpha, beta)
            if v > best_v:  # strict: a tie goes to the arm that sorts first
                best, best_v = a, v
        wins[best] += 1
    return {a: wins[a] / draws for a in arms}


def shares(p: Mapping[str, float], prior_share: Mapping[str, float], explore: float = 0.5) -> dict[str, float]:
    arms = sorted(set(p) | set(prior_share))
    return {a: (1.0 - explore) * float(p.get(a, 0.0)) + explore * float(prior_share.get(a, 0.0)) for a in arms}


def expand_pool(shares_: Mapping[str, float], size: int = 12) -> list[str] | None:
    """A `size` slot pool from shares: every arm at least one slot, the rest by largest remainder, ordered by smooth
    weighted round robin. None when the spread rule fails (see 3.6)."""
    arms = sorted(shares_)
    if not arms or size < len(arms):
        return None
    total = sum(max(float(shares_[a]), 0.0) for a in arms)
    if total <= 0:
        norm = {a: 1.0 / len(arms) for a in arms}
    else:
        norm = {a: max(float(shares_[a]), 0.0) / total for a in arms}
    remaining = size - len(arms)
    ideal = {a: remaining * norm[a] for a in arms}
    slots = {a: 1 + int(math.floor(ideal[a] + 1e-9)) for a in arms}
    left = size - sum(slots.values())
    order = sorted(arms, key=lambda a: (-(ideal[a] - math.floor(ideal[a] + 1e-9)), a))
    i = 0
    while left > 0 and order:
        slots[order[i % len(order)]] += 1
        left -= 1
        i += 1
    while left < 0:  # float noise guard: never over-allocate
        big = max(arms, key=lambda a: (slots[a], a))
        slots[big] -= 1
        left += 1
    current = {a: 0.0 for a in arms}
    out: list[str] = []
    for _ in range(size):
        for a in arms:
            current[a] += slots[a]
        leader = max(arms, key=lambda a: (current[a], -arms.index(a)))
        current[leader] -= size
        out.append(leader)
    if len(out) != size or len(set(out)) < 3:
        return None
    if _has_cyclic_repeat(out):
        out = _interleave(slots, size)  # smooth round robin can end next to its own start: spread by interleaving
        if _has_cyclic_repeat(out):
            return None
    return out


def _has_cyclic_repeat(pool: Sequence[str]) -> bool:
    n = len(pool)
    return any(pool[k] == pool[(k + 1) % n] for k in range(n))


def _interleave(slots: Mapping[str, int], size: int) -> list[str]:
    """Fill the even positions, then the odd ones, biggest arm first. Valid whenever no arm needs more than half."""
    order = sorted(slots, key=lambda a: (-slots[a], a))
    seq = [a for a in order for _ in range(slots[a])]
    positions = list(range(0, size, 2)) + list(range(1, size, 2))
    out = [""] * size
    for pos, arm in zip(positions, seq):
        out[pos] = arm
    return out


# ---- settings ------------------------------------------------------------------------------------------

def _warn_once(cfg: Any, key: str, msg: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        log_event(cfg, STAGE, "warn", msg)
    except Exception:
        pass


def _settings(cfg: Any) -> dict[str, Any]:
    raw = (getattr(cfg, "settings", None) or {}).get("learn")
    return raw if isinstance(raw, dict) else {}


def setting(cfg: Any, name: str) -> Any:
    """settings.learn.<name> read at call time; a bad value falls back to the default with one warning."""
    default = DEFAULTS[name]
    raw = _settings(cfg)
    if name not in raw:
        return default
    v = raw[name]
    ok = True
    try:
        if name == "enabled":
            if not isinstance(v, bool):
                ok = False
        elif isinstance(default, int) and not isinstance(default, bool):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
                ok = False
            else:
                v = int(v)
                ok = v >= 1
        else:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                ok = False
            else:
                v = float(v)
                if name == "explore":
                    ok = 0.0 <= v <= 1.0
                elif name in ("reward_ref_usd", "mult_min", "mult_max"):
                    ok = v > 0
                else:
                    ok = v >= 0
    except (TypeError, ValueError):
        ok = False
    if ok and name in ("mult_min", "mult_max"):
        lo = float(raw.get("mult_min", DEFAULTS["mult_min"])) if name == "mult_max" else v
        hi = v if name == "mult_max" else float(raw.get("mult_max", DEFAULTS["mult_max"]))
        try:
            ok = float(lo) <= float(hi)
        except (TypeError, ValueError):
            ok = False
    if not ok:
        _warn_once(cfg, f"setting:{name}", f"settings.learn.{name} is invalid ({v!r}); using default {default!r}")
        return default
    return v


def enabled(conn: sqlite3.Connection, cfg: Any) -> bool:
    try:
        on = bool(setting(cfg, "enabled"))
        f = _db_file(conn)
        if f:
            if len(_OFF_BY_DB) > 64:
                _OFF_BY_DB.clear()
            _OFF_BY_DB[f] = not on
        if not on:
            return False
        return db.kv_get(conn, "learn:off") != "1"
    except Exception:
        return False


# ---- policy storage ----------------------------------------------------------------------------------

def _policy_raw(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM learn_policy WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _policy(conn: sqlite3.Connection, key: str, cfg: Any = None) -> Any:
    """Parsed policy value, or None when missing or not valid JSON (one warning per key per process)."""
    raw = _policy_raw(conn, key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        if cfg is not None:
            _warn_once(cfg, f"policy:{key}", f"learn_policy {key} is not valid JSON; ignoring it")
        else:
            _WARNED.add(f"policy:{key}")
        return None


def _set_policy(conn: sqlite3.Connection, key: str, value: Any, now: datetime) -> None:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"))
    conn.execute("INSERT INTO learn_policy(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, text, iso(now)))


def _valid_bucket_weights(v: Any) -> dict[str, float] | None:
    if not isinstance(v, dict) or not v:
        return None
    out: dict[str, float] = {}
    for k, w in v.items():
        if k not in LENGTH_BUCKETS or isinstance(w, bool) or not isinstance(w, (int, float)):
            return None
        if not math.isfinite(float(w)) or float(w) < 0:
            return None
        out[k] = float(w)
    return out if sum(out.values()) > 0 else None


def _valid_pool(v: Any) -> list[str] | None:
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
        return None
    return list(v) if len(set(v)) >= 3 else None


def _db_file(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2]) if row is not None and row[2] else ""
    except Exception:
        return ""


def _home_settings_off(conn: sqlite3.Connection) -> bool:
    """settings.learn.enabled is false in the accounts.yaml of the home that holds this connection's db."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        dbfile = row[2] if row is not None else ""
        if not dbfile:
            return False
        f = Path(dbfile).parent / "accounts.yaml"
        st = f.stat()
        hit = _HOME_YAML.get(str(f))
        if hit is not None and hit[0] == st.st_mtime_ns:
            return hit[1]
        import yaml

        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        learn_s = ((data.get("settings") or {}) if isinstance(data, dict) else {}).get("learn")
        off = isinstance(learn_s, dict) and learn_s.get("enabled") is False
        if len(_HOME_YAML) > 32:
            _HOME_YAML.clear()
        _HOME_YAML[str(f)] = (st.st_mtime_ns, off)
        return off
    except Exception:
        return False


def _off_without_cfg(conn: sqlite3.Connection) -> bool:
    """Learning is off for a caller that has no cfg: the kill switch, the settings switch last seen for this db file, or the
    home's own settings file."""
    try:
        return db.kv_get(conn, "learn:off") == "1" or _OFF_BY_DB.get(_db_file(conn), False) or _home_settings_off(conn)
    except Exception:
        return False


def campaign_multiplier(conn: sqlite3.Connection, c: Campaign, cfg: Any = None) -> float:
    """Stored multiplier for the campaign's group; 1.0 when none, when learning is off, or on any error."""
    try:
        if cfg is not None:
            if not enabled(conn, cfg):
                return 1.0
        elif _off_without_cfg(conn):
            return 1.0
        raw = _policy_raw(conn, f"campaign_mult:{campaign_group(c)}")
        if raw is None:
            return 1.0
        m = float(json.loads(raw))
        if not math.isfinite(m) or m <= 0:
            return 1.0
        lo = setting(cfg, "mult_min") if cfg is not None else DEFAULTS["mult_min"]
        hi = setting(cfg, "mult_max") if cfg is not None else DEFAULTS["mult_max"]
        return min(max(m, float(lo)), float(hi))
    except Exception:
        return 1.0


def adjusted_score(conn: sqlite3.Connection, c: Campaign, cfg: Any = None) -> float:
    if c.score <= 0:
        return 0.0
    return c.score * campaign_multiplier(conn, c, cfg)


def option_overrides(conn: sqlite3.Connection, cfg: Any, platform: str | None = None,
                     now: datetime | None = None) -> dict[str, Any]:
    """Pipeline options learned from results: only ALLOWED_OPTION_KEYS, {} when off, cold or malformed."""
    try:
        if not enabled(conn, cfg):
            return {}
        if platform:
            from . import postquality

            if postquality.enabled(cfg):  # a platform's mix comes from how long people watched there (PQ5, PQ6)
                return postquality.option_mix(conn, cfg, platform, _aware(now))[0]
        out: dict[str, Any] = {}
        bw = _valid_bucket_weights(_policy(conn, "bucket_weights", cfg))
        if bw:
            out["bucket_weights"] = bw
        hooks = _valid_pool(_policy(conn, "hook_archetypes", cfg))
        if hooks:
            out["hook_archetypes"] = hooks
        caps = _valid_pool(_policy(conn, "caption_presets", cfg))
        if caps:
            out["caption_presets"] = caps
        return {k: v for k, v in out.items() if k in ALLOWED_OPTION_KEYS}
    except Exception:
        return {}


# ---- transaction helper -------------------------------------------------------------------------------

@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    """One IMMEDIATE transaction, or join the one already open. Commits on success, rolls back on error."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


# ---- collect ------------------------------------------------------------------------------------------

def _aware(dt: datetime | None) -> datetime:
    dt = dt or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hook_from_evidence(cfg: Any, post_id: int) -> str | None:
    try:
        ev = json.loads((cfg.evidence_dir / f"{post_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(ev, dict):
        return None
    for path in (("hook", "archetype"), ("variety", "hook_archetype")):
        cur: Any = ev
        for k in path:
            cur = cur.get(k) if isinstance(cur, dict) else None
        if isinstance(cur, str) and cur:
            return cur
    return None


def _latest_views(conn: sqlite3.Connection, post_id: int) -> int | None:
    row = conn.execute("SELECT views FROM metrics WHERE post_id=? AND views IS NOT NULL "
                       "ORDER BY ts DESC, rowid DESC LIMIT 1", (post_id,)).fetchone()
    return int(row["views"]) if row else None


def collect(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> int:
    """Create or refresh `learn_obs` rows from the foreign tables (read only). Returns rows inserted or changed."""
    from . import track
    from .post import pacing

    now = _aware(now)
    settle = timedelta(hours=float(setting(cfg, "settle_hours")))
    ref = float(setting(cfg, "reward_ref_usd"))
    tz = pacing.zone(cfg)
    changed = 0
    rows = conn.execute(
        "SELECT p.id pid, p.clip_id, p.account_id, p.platform, p.posted_at, s.status sstatus, s.paid_usd "
        "FROM posts p JOIN clips c ON c.id=p.clip_id JOIN submissions s ON s.post_id=p.id "
        "WHERE p.status='published' AND p.posted_at IS NOT NULL AND p.posted_at != '' "
        f"AND s.status IN ({','.join('?' * len(ELIGIBLE_SUBMISSION))}) ORDER BY p.id", ELIGIBLE_SUBMISSION).fetchall()
    events_cache: dict[str, list[datetime]] = {}
    with _tx(conn):
        keep: set[int] = set()
        for r in rows:
            posted = db._event_time(r["posted_at"])
            clip = db.get_clip(conn, r["clip_id"])
            camp = db.get_campaign(conn, clip.campaign_id) if clip else None
            if posted is None or clip is None or camp is None:
                continue
            pid = int(r["pid"])
            keep.add(pid)
            existing = conn.execute("SELECT * FROM learn_obs WHERE post_id=?", (pid,)).fetchone()
            if existing is not None and existing["final"]:
                continue
            age = max(now - posted, timedelta(0))
            paid = float(r["paid_usd"] or 0.0)
            views = _latest_views(conn, pid)
            settled = (age >= settle and views is not None) or paid > 0
            if not settled:
                if existing is not None:
                    conn.execute("DELETE FROM learn_obs WHERE post_id=?", (pid,))
                    changed += 1
                continue
            if paid > 0:
                value = paid
            elif r["sstatus"] == "rejected":
                value = 0.0
            else:
                value = float(track.estimate_usd(camp, r["platform"], int(views or 0)))
            acct = r["account_id"] or ""
            if acct not in events_cache:
                evs = []
                for e in conn.execute("SELECT ts FROM account_events WHERE account_id=? AND kind IN (%s)"
                                      % ",".join("?" * len(BLOCKING_EVENTS)), (acct, *BLOCKING_EVENTS)):
                    t = db._event_time(e["ts"])
                    if t is not None:
                        evs.append(t)
                events_cache[acct] = evs
            blocked = int(any(posted < t <= posted + timedelta(hours=BLOCK_WINDOW_H) for t in events_cache[acct]))
            reward = post_reward(value, bool(blocked), ref)
            local = posted.astimezone(tz)
            hook = (clip.hook_archetype or "").strip() or _hook_from_evidence(cfg, pid)
            final = int(age >= timedelta(days=FINAL_AFTER_DAYS) or r["sstatus"] == "paid")
            vals = (iso(posted), acct, r["platform"], camp.id, campaign_group(camp), length_bucket_of(clip.duration_s),
                    hook or None, (clip.caption_preset or "").strip() or None, hour_block(local),
                    float(value), float(reward), blocked, final)
            if existing is not None:
                old = (existing["posted_at"], existing["account_id"], existing["platform"], existing["campaign_id"],
                       existing["campaign_group"], existing["length_bucket"], existing["hook_archetype"],
                       existing["caption_preset"], existing["hour_block"], float(existing["value_usd"]),
                       float(existing["reward"]), int(existing["blocked_after"]), int(existing["final"]))
                if old == vals:
                    continue
            conn.execute(
                "INSERT INTO learn_obs(post_id,posted_at,account_id,platform,campaign_id,campaign_group,length_bucket,"
                "hook_archetype,caption_preset,hour_block,value_usd,reward,blocked_after,final,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(post_id) DO UPDATE SET posted_at=excluded.posted_at,"
                "account_id=excluded.account_id,platform=excluded.platform,campaign_id=excluded.campaign_id,"
                "campaign_group=excluded.campaign_group,length_bucket=excluded.length_bucket,"
                "hook_archetype=excluded.hook_archetype,caption_preset=excluded.caption_preset,"
                "hour_block=excluded.hour_block,value_usd=excluded.value_usd,reward=excluded.reward,"
                "blocked_after=excluded.blocked_after,final=excluded.final,updated_at=excluded.updated_at",
                (pid, *vals, iso(now)))
            changed += 1
        for r in conn.execute("SELECT post_id FROM learn_obs").fetchall():
            if int(r["post_id"]) not in keep:
                conn.execute("DELETE FROM learn_obs WHERE post_id=?", (r["post_id"],))
                changed += 1
    return changed


# ---- update --------------------------------------------------------------------------------------------

def _clean(line: str) -> str:
    line = line.replace(EM, ", ")
    line = line.encode("ascii", "ignore").decode("ascii")
    if len(line) > LINE_MAX:
        line = line[:LINE_MAX - 3].rstrip(", ") + "..."
    return line


def _ratio(x: float) -> str:
    return f"{x:.2f}"


def _usd(x: float) -> str:
    return f"${x:.2f}"


class _Obs:
    __slots__ = ("arm", "reward", "weight", "value")

    def __init__(self, arm: str, reward: float, weight: float, value: float) -> None:
        self.arm, self.reward, self.weight, self.value = arm, reward, weight, value


def _dimension_obs(conn: sqlite3.Connection, dim: str, now: datetime) -> list[_Obs]:
    out: list[_Obs] = []
    for r in conn.execute(f"SELECT posted_at, {dim} arm, reward, value_usd, blocked_after FROM learn_obs "
                          f"WHERE {dim} IS NOT NULL AND {dim} != '' ORDER BY post_id"):
        posted = db._event_time(r["posted_at"])
        age_days = max((now - posted).total_seconds() / 86400.0, 0.0) if posted else 0.0
        out.append(_Obs(str(r["arm"]), float(r["reward"]), obs_weight(age_days, bool(r["blocked_after"])),
                        float(r["value_usd"])))
    return out


def _arm_set(dim: str, obs: list[_Obs]) -> list[str]:
    seen = sorted({o.arm for o in obs})
    if dim == "length_bucket":
        return [b for b in LENGTH_BUCKETS]
    if dim == "hook_archetype":
        return list(HOOK_ARCHETYPES) if obs else []
    if dim == "caption_preset":
        return sorted(set(CAPTION_PRESETS) | set(seen)) if obs else []
    if dim == "hour_block":
        return list(HOUR_BLOCKS)
    return seen


def _prior_share(dim: str, arms: list[str]) -> dict[str, float]:
    if dim == "length_bucket":
        return {b: BUCKET_PRIOR_WEIGHTS.get(b, 1.0) / BUCKET_TOTAL for b in arms}
    return {a: 1.0 / len(arms) for a in arms}


def _analyse(dim: str, obs: list[_Obs], cfg: Any, now: datetime) -> dict[str, Any]:
    """Posterior, P(best) and mixed shares for one dimension. Raises ValueError on a degenerate posterior."""
    arms = _arm_set(dim, obs)
    if not arms:
        return {"arms": {}, "m_pool": None}
    wsum = sum(o.weight for o in obs)
    m_pool = (sum(o.weight * o.reward for o in obs) / wsum) if wsum > 0 else 0.5
    m_pool = min(max(m_pool, POOL_CLAMP[0]), POOL_CLAMP[1])
    by_arm: dict[str, list[_Obs]] = {a: [] for a in arms}
    for o in obs:
        if o.arm in by_arm:
            by_arm[o.arm].append(o)
    min_arm_n = int(setting(cfg, "min_arm_n"))
    explore = float(setting(cfg, "explore"))
    post = {a: posterior([(o.reward, o.weight) for o in by_arm[a]], m_pool) for a in arms}
    prior = _prior_share(dim, arms)
    eligible = [a for a in arms if len(by_arm[a]) >= min_arm_n]
    seed = f"{dim}|{len(obs)}|{now.date().isoformat()}"
    pb = p_best({a: post[a] for a in eligible}, seed) if eligible else {}
    mass = sum(prior[a] for a in eligible)
    p_adj = {a: (pb[a] * mass if a in pb else prior[a]) for a in arms}
    sh = shares(p_adj, prior, explore)
    result: dict[str, Any] = {"arms": {}, "m_pool": m_pool, "prior": prior}
    for a in arms:
        rs = by_arm[a]
        alpha, beta = post[a]
        result["arms"][a] = {
            "n": len(rs),
            "reward_mean": (sum(o.reward for o in rs) / len(rs)) if rs else None,
            "value_mean_usd": (sum(o.value for o in rs) / len(rs)) if rs else None,
            "alpha": alpha, "beta": beta,
            "p_best": pb.get(a, 0.0), "share": sh[a],
        }
    return result


def _others_mean(obs: list[_Obs], arm: str) -> float:
    rest = [o.value for o in obs if o.arm != arm]
    return sum(rest) / len(rest) if rest else 0.0


def _best_arm(info: dict[str, Any]) -> str | None:
    best, bp = None, -1.0
    for a in sorted(info["arms"]):
        if info["arms"][a]["n"] > 0 and info["arms"][a]["p_best"] > bp:
            best, bp = a, info["arms"][a]["p_best"]
    return best


def _add_change(conn: sqlite3.Connection, now: datetime, dim: str, subject: str | None, old: Any, new: Any,
                n_obs: int, line: str, changes: list[str]) -> None:
    line = _clean(line)
    conn.execute("INSERT INTO learn_changes(ts,dimension,subject,old_value,new_value,n_obs,line) VALUES(?,?,?,?,?,?,?)",
                 (iso(now), dim, subject, json.dumps(old, sort_keys=True), json.dumps(new, sort_keys=True), n_obs, line))
    changes.append(line)


def _fit_line(prefix: str, items: list[str], suffix: str) -> str:
    """prefix + items + suffix within LINE_MAX; drops trailing items and appends an ellipsis when too long."""
    for k in range(len(items), 0, -1):
        body = ", ".join(items[:k]) + (", ..." if k < len(items) else "")
        line = f"{prefix}{body}{suffix}"
        if len(line) <= LINE_MAX:
            return line
    return f"{prefix}{items[0] if items else ''}{suffix}"


def _meta(conn: sqlite3.Connection) -> dict[str, Any]:
    raw = _policy_raw(conn, "meta")
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def _apply_mix(conn: sqlite3.Connection, now: datetime, cfg: Any, dim: str, info: dict[str, Any], obs: list[_Obs],
               first: bool, changes: list[str], meta: dict[str, Any]) -> bool:
    """length_bucket, hook_archetype, caption_preset. Returns True when meta changed."""
    delta = float(setting(cfg, "change_min_delta"))
    size = int(setting(cfg, "pool_size"))
    arms = list(info["arms"])
    if not arms or not obs:
        return False
    new_sh = {a: info["arms"][a]["share"] for a in arms}
    best = _best_arm(info)
    bi = info["arms"][best] if best else None
    tail = ""
    if bi is not None:
        if dim == "length_bucket":
            tail = (f" (best {best}: P(best) {_ratio(bi['p_best'])}, avg {_usd(bi['value_mean_usd'] or 0.0)} per post vs "
                    f"{_usd(_others_mean(obs, best))} for the others, {bi['n']} posts).")
        else:
            tail = (f" (best {best}: P(best) {_ratio(bi['p_best'])}, avg {_usd(bi['value_mean_usd'] or 0.0)} vs "
                    f"{_usd(_others_mean(obs, best))}, {bi['n']} posts).")
    n_obs = len(obs)
    if dim == "length_bucket":
        old_w = _valid_bucket_weights(_policy(conn, "bucket_weights", cfg))
        old_sh = ({b: old_w.get(b, 0.0) / (sum(old_w.values()) or 1.0) for b in LENGTH_BUCKETS} if old_w
                  else dict(info["prior"]))
        moved = max(abs(new_sh[a] - old_sh.get(a, 0.0)) for a in arms)
        if not first and old_w is not None and moved < delta:
            return False
        new_w = {a: round(new_sh[a] * BUCKET_TOTAL, 2) for a in arms}
        _set_policy(conn, "bucket_weights", new_w, now)
        old_w_disp = old_w or dict(BUCKET_PRIOR_WEIGHTS)
        items = [f"{a} {old_w_disp.get(a, BUCKET_PRIOR_WEIGHTS[a]):.2f}->{new_w[a]:.2f}" for a in arms]
        _add_change(conn, now, dim, None, old_w_disp, new_w, n_obs,
                    _fit_line("Learning: clip length mix ", items, tail or "."), changes)
        return False
    label = "hook style mix" if dim == "hook_archetype" else "caption style mix"
    pk, sk = (("hook_archetypes", "hook_shares") if dim == "hook_archetype" else ("caption_presets", "caption_shares"))
    stored_sh = _policy(conn, sk, cfg)
    stored_pool = _valid_pool(_policy(conn, pk, cfg))
    old_sh = ({a: float(stored_sh.get(a, 0.0)) for a in arms} if isinstance(stored_sh, dict) and stored_pool
              else dict(info["prior"]))
    moved = max(abs(new_sh[a] - old_sh.get(a, 0.0)) for a in arms)
    if not first and stored_pool is not None and moved < delta:
        return False
    pool = expand_pool(new_sh, size)
    sig = json.dumps({a: round(new_sh[a], 2) for a in arms}, sort_keys=True)
    warned = meta.setdefault("spread", {})
    if pool is None:
        if warned.get(dim) != sig:
            warned[dim] = sig
            _add_change(conn, now, dim, None, None, None, n_obs,
                        f"Learning: pool for {dim} kept at previous value (spread rule)", changes)
            return True
        return False
    if dim in warned:
        warned.pop(dim)
        meta_changed = True
    else:
        meta_changed = False
    new_round = {a: round(new_sh[a], 4) for a in arms}
    _set_policy(conn, pk, pool, now)
    _set_policy(conn, sk, new_round, now)
    items = [f"{a} {old_sh.get(a, 0.0):.2f}->{new_sh[a]:.2f}" for a in arms]
    _add_change(conn, now, dim, None, old_sh, new_round, n_obs,
                _fit_line(f"Learning: {label} ", items, tail or "."), changes)
    return meta_changed


def _apply_campaigns(conn: sqlite3.Connection, now: datetime, cfg: Any, info: dict[str, Any], obs: list[_Obs],
                     first: bool, changes: list[str]) -> None:
    delta = float(setting(cfg, "change_min_delta"))
    min_group = int(setting(cfg, "min_group_n"))
    lo, hi = float(setting(cfg, "mult_min")), float(setting(cfg, "mult_max"))
    m_pool = info["m_pool"]
    new: dict[str, float] = {}
    for g, a in info["arms"].items():
        if a["n"] >= min_group:
            post_mean = a["alpha"] / (a["alpha"] + a["beta"])
            new[g] = round(min(max(post_mean / m_pool, lo), hi), 2)
    overall = (sum(o.value for o in obs) / len(obs)) if obs else 0.0
    for g in sorted(new):
        key = f"campaign_mult:{g}"
        raw = _policy_raw(conn, key)
        try:
            old = float(json.loads(raw)) if raw is not None else None
        except (ValueError, TypeError):
            old = None
        if old is not None and abs(new[g] - old) < delta:
            continue
        _set_policy(conn, key, f"{new[g]:.2f}", now)
        old_v = old if old is not None else 1.0
        if abs(new[g] - old_v) < 1e-9 and old is None:
            continue  # first write at 1.00: nothing to say
        a = info["arms"][g]
        _add_change(conn, now, "campaign_group", g, old_v, new[g], a["n"],
                    f"Learning: campaign group {g} priority x{old_v:.2f}->x{new[g]:.2f} "
                    f"(avg {_usd(a['value_mean_usd'] or 0.0)} per post over {a['n']} posts vs "
                    f"{_usd(overall)} across all groups).", changes)
    for r in conn.execute("SELECT key FROM learn_policy WHERE key LIKE 'campaign_mult:%'").fetchall():
        if r["key"].split(":", 1)[1] not in new:
            conn.execute("DELETE FROM learn_policy WHERE key=?", (r["key"],))


def _apply_hour(conn: sqlite3.Connection, now: datetime, cfg: Any, info: dict[str, Any], obs: list[_Obs],
                changes: list[str]) -> None:
    total = len(obs)
    best = _best_arm(info) if info["arms"] else None
    ok = bool(best) and total >= HOUR_N_MIN and info["arms"][best]["p_best"] >= HOUR_P_MIN
    stored = _policy(conn, "advisory:hour_block", cfg)
    if not ok:
        if stored is not None or _policy_raw(conn, "advisory:hour_block") is not None:
            conn.execute("DELETE FROM learn_policy WHERE key='advisory:hour_block'")
        return
    pb = round(info["arms"][best]["p_best"], 2)
    n_best = info["arms"][best]["n"]
    val = {"arm": best, "p_best": pb, "n": total}
    if isinstance(stored, dict) and stored.get("arm") == best:
        try:
            if abs(float(stored.get("p_best", 0.0)) - pb) < float(setting(cfg, "change_min_delta")):
                return
        except (TypeError, ValueError):
            pass
    _set_policy(conn, "advisory:hour_block", val, now)
    if isinstance(stored, dict) and stored.get("arm") == best:
        return  # same arm, only the confidence moved: no new line
    _add_change(conn, now, "hour_block", best, stored, val, total,
                f"Learning: advisory only, {best} posts ({HOUR_LABELS[best]}) earn most (P(best) {_ratio(pb)}, "
                f"{n_best} posts vs {total - n_best} others). Pacing is unchanged; edit active_hours yourself if you "
                f"want to shift.", changes)


def _write_arms(conn: sqlite3.Connection, now: datetime, dim: str, info: dict[str, Any]) -> None:
    conn.execute("DELETE FROM learn_arms WHERE dimension=?", (dim,))
    for a, v in info["arms"].items():
        conn.execute("INSERT INTO learn_arms(dimension,arm,n,reward_mean,value_mean_usd,alpha,beta,p_best,share,updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (dim, a, v["n"], v["reward_mean"], v["value_mean_usd"], v["alpha"], v["beta"], v["p_best"],
                      v["share"], iso(now)))


def update(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> dict[str, Any]:
    """Collect, rebuild arm statistics and write policy. Never raises."""
    try:
        return _update(conn, cfg, _aware(now))
    except Exception as e:  # noqa: BLE001  (learning must never kill the loop)
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception:
            pass
        try:
            log_event(cfg, STAGE, "error", "learn update failed", error=repr(e))
        except Exception:
            pass
        return {"active": False, "error": repr(e)}


def _update(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict[str, Any]:
    if not enabled(conn, cfg):
        return {"active": False, "reason": "disabled"}
    if conn.in_transaction:
        conn.commit()
    with _tx(conn):
        collect(conn, cfg, now)
        n = conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"]
        need = int(setting(cfg, "min_settled_posts"))
        meta = _meta(conn)
        changes: list[str] = []
        if n < need:
            had = bool(meta.get("active")) or conn.execute(
                "SELECT 1 FROM learn_policy WHERE key != 'meta' LIMIT 1").fetchone() is not None
            conn.execute("DELETE FROM learn_policy WHERE key != 'meta'")
            conn.execute("DELETE FROM learn_arms")
            if had:
                _add_change(conn, now, "meta", None, None, None, n,
                            f"Learning: paused, only {n} settled posts (need {need}); all choices are back to defaults.",
                            changes)
            if meta.get("active") or meta.get("spread"):
                meta = {"active": False}
                _set_policy(conn, "meta", meta, now)
            return {"active": False, "reason": "cold_start", "settled": n}

        first = not meta.get("active")
        meta_before = json.dumps(meta, sort_keys=True)
        if first:
            meta["active"] = True
            _add_change(conn, now, "meta", None, None, None, n,
                        f"Learning: active after {n} settled posts (campaign groups, clip length, hook style, caption "
                        f"style). Pacing and safety gates are never changed.", changes)
        dims_out: dict[str, dict[str, Any]] = {}
        for dim in DIMENSIONS:
            obs = _dimension_obs(conn, dim, now)
            try:
                info = _analyse(dim, obs, cfg, now)
            except ValueError as e:
                log_event(cfg, STAGE, "error", f"learn dimension {dim} skipped", error=repr(e))
                continue
            _write_arms(conn, now, dim, info)
            dims_out[dim] = {a: {"n": v["n"], "p_best": v["p_best"], "share": v["share"]}
                             for a, v in info["arms"].items()}
            if not info["arms"] or not obs:
                continue
            if dim == "campaign_group":
                _apply_campaigns(conn, now, cfg, info, obs, first, changes)
            elif dim == "hour_block":
                _apply_hour(conn, now, cfg, info, obs, changes)
            else:
                _apply_mix(conn, now, cfg, dim, info, obs, first, changes, meta)
        if json.dumps(meta, sort_keys=True) != meta_before:
            _set_policy(conn, "meta", meta, now)
        return {"active": True, "settled": n, "changes": changes, "dimensions": dims_out}


# ---- reading -----------------------------------------------------------------------------------------

def recent_changes(conn: sqlite3.Connection, since: datetime) -> list[str]:
    """`learn_changes` lines since `since`, oldest first."""
    cut = iso(_aware(since))
    return [r["line"] for r in conn.execute("SELECT line FROM learn_changes WHERE ts >= ? ORDER BY ts ASC, id ASC", (cut,))]


def status(conn: sqlite3.Connection, cfg: Any) -> dict[str, Any]:
    meta = _meta(conn)
    dims: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT dimension, arm, n, p_best, share FROM learn_arms ORDER BY dimension, arm"):
        dims.setdefault(r["dimension"], {})[r["arm"]] = {"n": r["n"], "p_best": r["p_best"], "share": r["share"]}
    policy: dict[str, Any] = {}
    for r in conn.execute("SELECT key, value FROM learn_policy WHERE key != 'meta' ORDER BY key"):
        try:
            policy[r["key"]] = json.loads(r["value"])
        except ValueError:
            policy[r["key"]] = r["value"]
    last = [r["line"] for r in conn.execute("SELECT line FROM learn_changes ORDER BY ts DESC, id DESC LIMIT 5")][::-1]
    on = enabled(conn, cfg)
    return {
        "enabled": on,
        "active": bool(on and meta.get("active")),
        "settled": conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"],
        "dimensions": dims,
        "policy": policy,
        "last_changes": last,
    }


_DIM_KEYS = {
    "campaign_group": ("campaign_mult:%",),
    "length_bucket": ("bucket_weights",),
    "hook_archetype": ("hook_archetypes", "hook_shares"),
    "caption_preset": ("caption_presets", "caption_shares"),
    "hour_block": ("advisory:hour_block",),
}


def reset(conn: sqlite3.Connection, dimension: str | None = None, now: datetime | None = None) -> int:
    """Back to defaults. All dimensions: delete observations, arm stats and policy. One dimension: its arm stats and
    policy keys. Keeps learn_changes. Returns rows deleted from learn_obs, learn_arms and learn_policy."""
    if dimension is not None and dimension not in DIMENSIONS:
        raise ValueError(f"unknown dimension {dimension!r}; expected one of {', '.join(DIMENSIONS)}")
    now = _aware(now)
    deleted = 0
    with _tx(conn):
        if dimension is None:
            for t in ("learn_obs", "learn_arms", "learn_policy"):
                deleted += conn.execute(f"DELETE FROM {t}").rowcount
        else:
            deleted += conn.execute("DELETE FROM learn_arms WHERE dimension=?", (dimension,)).rowcount
            for k in _DIM_KEYS[dimension]:
                if "%" in k:
                    deleted += conn.execute("DELETE FROM learn_policy WHERE key LIKE ?", (k,)).rowcount
                else:
                    deleted += conn.execute("DELETE FROM learn_policy WHERE key=?", (k,)).rowcount
        n = conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"]
        conn.execute("INSERT INTO learn_changes(ts,dimension,subject,old_value,new_value,n_obs,line) VALUES(?,?,?,?,?,?,?)",
                     (iso(now), dimension or "meta", None, None, None, n,
                      _clean(f"Learning: reset ({dimension or 'all'}) by owner; choices are back to defaults.")))
    return deleted
