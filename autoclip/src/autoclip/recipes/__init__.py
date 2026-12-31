"""Viral recipes: why one public short clip broke out on its account, and our own clip along the same lines
(docs/INVARIANTS.md, VR1 to VR17). References are looked at, never posted, cut or used as footage (VR8)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import quote_plus, urlparse

from .. import db, joinpolicy
from ..config import iso, log_event
from ..research import campaign_problem, canonical_url, origin_url
from ..research import extract as _extract
from ..research import store as research_store
from ..research.allowed import resolve_allowed
from ..research.client import ResearchClient, Skipped
from ..research.models import parse_ts
from ..research.params import params as research_params
from ..research.rank import host_of, youtube_id
from . import media as _media
from . import model as _model
from . import rules, store

STAGE = "recipes"
DEFAULTS = {"enabled": True, "max_requests": 60, "max_model_calls": 6, "max_model_calls_day": 20,
            "time_budget_s": 900.0}
SEARCH_LIMIT = 15
ACCOUNT_LIMIT = 40
UPLOADS_LIMIT = 100  # an uploads list mixes Shorts with other videos
BASELINES_PER_SUBJECT = 10
ACCOUNTS_TRIED_PER_SUBJECT = 25  # accounts asked for their Shorts tab; those without a match cost one request
HASHTAG_DETAILS = 10
DETAILS_PER_SUBJECT = 12
ANALYSES_PER_SUBJECT = 3
LONG_VIDEOS_PER_SUBJECT = 3
SHORT_MAX_S = 180.0
# YouTube's own search filters, public and logged out: "under 4 minutes" uploaded this week, this month, and this
# month by view count. Its Shorts tab gives no view counts, so accounts are read through their uploads list.
SEARCH_URLS = tuple("https://www.youtube.com/results?search_query={q}&sp=" + sp
                    for sp in ("EgQIAxgB", "EgQIBBgB", "CAMSBAgEGAE%3D"))


def uploads_url(channel_id: str) -> str:
    return f"https://www.youtube.com/playlist?list=UU{channel_id[2:]}"


def settings(cfg: Any) -> dict:
    out = dict(DEFAULTS, creators=[], queries={})
    all_settings = getattr(cfg, "settings", None)
    raw = all_settings.get("recipes") if isinstance(all_settings, dict) else None
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        if k == "enabled":
            out[k] = v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off")
        elif k in DEFAULTS:
            try:
                out[k] = max(0.0, float(v))
            except (TypeError, ValueError):
                pass
        elif k == "creators" and isinstance(v, list):
            out[k] = [c for c in v if isinstance(c, dict) and str(c.get("name") or "").strip()]
        elif k == "queries" and isinstance(v, dict):
            out[k] = v
    return out


def _aware(dt: datetime | None) -> datetime:
    dt = dt or datetime.now(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _works(conn: sqlite3.Connection, c: Any, now: datetime) -> bool:
    """VR1: may anything be looked up or applied for this campaign?"""
    return (c is not None and campaign_problem(c, now) is None and c.source != "warmup"
            and joinpolicy.block(conn, c) is None)


def _number(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 else None


def _published(info: dict) -> datetime | None:
    ts = _number(info.get("timestamp"))
    if ts:
        return datetime.fromtimestamp(ts, timezone.utc)
    day = str(info.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", day):
        try:
            return datetime.strptime(day, "%Y%m%d").replace(hour=12, tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _platform(url: str) -> str:
    host = host_of(url)
    for name in ("youtube", "tiktok", "instagram"):
        if name in host or (name == "youtube" and host == "youtu.be"):
            return name
    return ""


def _is_short(entry: dict) -> bool:
    url = str(entry.get("webpage_url") or "")
    d = _number(entry.get("duration"))
    if d is not None and not 0 < d <= SHORT_MAX_S:
        return False
    return bool(_platform(url)) and (d is not None or "/shorts/" in url or "/video/" in url or "/reel/" in url)


def _account_of(entry: dict) -> tuple[str, str, str]:
    """(stable account key, account name, the page that lists its shorts or '')."""
    url = str(entry.get("webpage_url") or "")
    platform = _platform(url)
    name = str(entry.get("channel") or entry.get("uploader") or entry.get("uploader_id") or "")
    if platform == "youtube" and entry.get("channel_id"):
        cid = str(entry["channel_id"])
        return cid, name or cid, uploads_url(cid) if cid.startswith("UC") else ""
    if platform == "tiktok":
        m = re.search(r"tiktok\.com/@([^/?#]+)", url)
        if m:
            return f"tiktok:{m.group(1).lower()}", name or m.group(1), f"https://www.tiktok.com/@{m.group(1)}"
    return "", name, ""


def _thumbnail(entry: dict, url: str) -> str:
    vid = youtube_id(url)
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else str(entry.get("thumbnail") or "")


def _aliases(subject: dict) -> list[str]:
    handles = [m.group(1) for page in subject["pages"] if (m := re.search(r"/@([^/?#]+)", page))]
    return list(dict.fromkeys([*subject["queries"], *handles]))


def _title_query(title: str) -> str:
    words = [w for w in re.findall(r"[^\W_]+", title or "") if w.lower() not in
             ("campaign", "clipping", "clips", "clip", "official", "the", "program", "rewards", "creator")]
    return " ".join(words[:5])


def subjects(conn: sqlite3.Connection, cfg: Any, now: datetime) -> list[dict]:
    """VR1. Each: key, campaign (or None), name, queries, pages (account pages listing shorts), long (video pages),
    footage (canonical campaign footage URLs, never stored as references)."""
    opts = settings(cfg)
    rows = conn.execute("SELECT id FROM campaigns").fetchall()
    live = {c.id: c for c in (db.get_campaign(conn, r["id"]) for r in rows) if _works(conn, c, now)}
    footage = {canonical_url(u) for r in rows for c in [db.get_campaign(conn, r["id"])] if c
               for u in (c.source_footage_urls or [])}
    out: list[dict] = []
    named_campaigns = set()
    for item in opts["creators"]:
        name, cid = str(item["name"]).strip(), item.get("campaign_id")
        if cid and cid not in live:
            continue
        named_campaigns.add(cid)
        url = str(item.get("url") or "").rstrip("/")
        pages = long = []
        if _platform(url) == "youtube":
            url = re.sub(r"/(shorts|videos|featured)$", "", url)
            pages, long = [f"{url}/shorts"], [f"{url}/videos"]
        elif url:
            pages, long = [url], []
        out.append({"key": f"campaign:{cid}" if cid else f"creator:{name.lower()}", "campaign": live.get(cid),
                    "name": name, "queries": [name], "pages": pages, "long": long, "footage": footage})
    for cid, c in live.items():
        queries = [str(q) for q in (opts["queries"].get(cid) or []) if str(q).strip()]
        pages, long, names = [], [], []
        try:
            allowed = resolve_allowed(c, cfg)
            for e in allowed.entries:
                if e.kind == "channel" and e.platform == "youtube":
                    pages.append(e.tab_url("shorts"))
                    long.append(e.tab_url("videos"))
                elif e.kind == "channel" and e.platform == "tiktok":
                    pages.append(e.url)
                if e.handle or e.creator_name:
                    names.append(e.creator_name or e.handle)
        except Exception as ex:  # noqa: BLE001  (a brief that cannot be read contributes no pages)
            log_event(cfg, STAGE, "warn", "allowed sources unreadable", campaign_id=cid, error=_extract.redact(repr(ex)))
        if cid in named_campaigns and not queries:
            continue
        queries = queries or list(dict.fromkeys(names))[:2] or [_title_query(c.title)]
        out.append({"key": f"campaign:{cid}", "campaign": c, "name": c.title, "queries": [q for q in queries if q][:2],
                    "pages": pages[:2], "long": long[:2], "footage": footage})

    merged: dict[str, dict] = {}
    for item in out:
        first = merged.setdefault(item["key"], item)
        if first is not item:
            for k in ("queries", "pages", "long"):
                first[k] = list(dict.fromkeys([*first[k], *item[k]]))
    out = list(merged.values())

    def last(s: dict) -> str:
        return db.kv_get(conn, f"recipes:last:{s['key']}", "") or ""

    return sorted(out, key=last)  # never looked at first, then the longest ago


class _Run:
    def __init__(self, conn, cfg, opts, now, client, media, model, clock, budget: int) -> None:
        self.conn, self.cfg, self.opts, self.now, self.client = conn, cfg, opts, now, client
        self.media, self.model, self.clock, self.budget = media, model, clock, budget
        self.media_requests = 0
        self.captions_refused = False
        self.model_calls = 0
        self.cost: float | None = 0.0
        self.found = 0
        self.errors = 0
        self.breakouts: set[str] = set()
        self.started = clock()

    def requests(self) -> int:
        return self.client.requests + self.media_requests

    def out_of_time(self) -> bool:
        return self.clock() - self.started >= self.opts["time_budget_s"]

    def warn(self, what: str, error: BaseException) -> None:
        self.errors += 1
        log_event(self.cfg, STAGE, "warn", what, error=_extract.redact(repr(error))[:300])

    def read(self, call: Callable[[], Any]) -> Any:
        """A research-client read that stays inside this run's budget; None when it did not happen."""
        if self.requests() >= self.budget:
            return None
        try:
            return call().data
        except Skipped:
            return None
        except Exception as e:  # noqa: BLE001
            if "does not have a" not in str(e):  # a channel without a Shorts tab is ordinary, not a fault
                self.warn("lookup failed", e)
            return None

    def look(self, url: str, call: Callable[[str], Any], *, captions: bool = False) -> Any:
        """A media read (captions, clip): same pacing, cooldown and budget as every other web read (VR13)."""
        host = host_of(url)
        if self.requests() >= self.budget or host in self.client.tripped or self.client.in_cooldown(host):
            return None
        if captions and self.captions_refused:
            return None
        self.client._pace(host)
        self.media_requests += 1
        try:
            return call(url)
        except Exception as e:  # noqa: BLE001
            if _extract.classify_error(str(e)) in ("rate_limited", "login_wall"):
                if captions:  # the caption endpoint has its own limit: stop asking it, not the whole site
                    self.captions_refused = True
                else:
                    self.client.trip(host)
            self.warn("clip unreadable", e)
            return None

    def words(self, url: str) -> list[tuple[str, float]]:
        cached = research_store.cache_read(self.conn, "words", url)
        if cached is not None and cached[0]:
            return [(str(w), float(t)) for w, t in cached[0]]
        got = self.look(url, self.media.words, captions=True)
        if got:
            research_store.cache_write(self.conn, "words", url, self.now, 30 * 86400, got)
        return got or []

    def may_ask(self) -> bool:
        day = f"recipes:model_calls:{self.now.date().isoformat()}"
        used = int(db.kv_get(self.conn, day, "0") or 0)
        if self.model_calls >= self.opts["max_model_calls"] or used >= self.opts["max_model_calls_day"]:
            return False
        db.kv_set(self.conn, day, used + 1)
        self.model_calls += 1
        return True

    # ---- one subject --------------------------------------------------------------------------------------------

    def own_uploads(self, page: str) -> str:
        """A YouTube channel's public uploads list, which has the view counts its Shorts tab leaves out."""
        m = re.search(r"youtube\.com/channel/(UC[\w-]{22})", page)
        if m:
            return uploads_url(m.group(1))
        if _platform(page) != "youtube":
            return page
        listed = self.read(lambda: self.client.flat(re.sub(r"/shorts$", "/videos", page), 1)) or []
        first = self.read(lambda: self.client.detail(listed[0]["webpage_url"])) if listed else None
        cid = str((first or {}).get("channel_id") or "")
        return uploads_url(cid) if cid.startswith("UC") else page

    def shorts_of(self, account: str, page: str, only: set[str] | None = None) -> list[dict] | None:
        """The account's Shorts with their view counts. On YouTube only what its Shorts tab lists is a Short (short
        horizontal videos are uploads too, and are not compared); the counts come from the uploads list."""
        if not account.startswith("UC"):
            return self.read(lambda: self.client.flat(page, ACCOUNT_LIMIT))
        tab = self.read(lambda: self.client.flat(f"https://www.youtube.com/channel/{account}/shorts", UPLOADS_LIMIT))
        if tab is None:
            return None
        ids = {canonical_url(str(x.get("webpage_url") or "")) for x in tab}
        if only is not None and not only & ids:
            return []  # none of the candidates is a Short: the uploads list is not worth a request
        listed = self.read(lambda: self.client.flat(page, UPLOADS_LIMIT))
        if listed is None:
            return None
        return [x for x in listed if canonical_url(str(x.get("webpage_url") or "")) in ids]

    def hashtag_shorts(self, query: str) -> list[dict]:
        """Search lists few Shorts; the public Shorts page of the query's hashtag lists only Shorts, without numbers,
        so the first few are read one by one."""
        tag = "".join(rules.norm(query))
        if not tag:
            return []
        listed = self.read(lambda: self.client.flat(f"https://www.youtube.com/hashtag/{tag}/shorts", HASHTAG_DETAILS))
        out = []
        for e in (listed or [])[:HASHTAG_DETAILS]:
            if self.out_of_time():
                break
            url = str(e.get("webpage_url") or "")
            got = self.read(lambda: self.client.detail(url)) if url else None
            if got:
                out.append({**got, "webpage_url": url})
        return out

    def candidates(self, subject: dict) -> list[dict]:
        entries: list[dict] = []
        for query in subject["queries"]:
            searches = [t.format(q=quote_plus(query)) for t in SEARCH_URLS]
            searches.append(SEARCH_URLS[1].format(q=quote_plus(f"{query} #shorts")))
            for url in searches:
                entries += self.read(lambda: self.client.flat(url, SEARCH_LIMIT)) or []
            entries += self.hashtag_shorts(query)
        for page in subject["pages"]:
            listing_url = self.own_uploads(page)
            own = self.read(lambda: self.client.flat(listing_url, ACCOUNT_LIMIT)) or []
            entries += [{**e, "own": True} for e in own]
        seen: dict[str, dict] = {}
        for e in entries:
            if not _is_short(e):
                continue
            url = canonical_url(str(e["webpage_url"]))
            if url not in subject["footage"]:  # VR8
                first = seen.setdefault(url, {**e, "url": url})
                if e.get("own"):
                    first["own"] = True
        return sorted(seen.values(), key=lambda e: -(_number(e.get("view_count")) or 0))

    def compare(self, subject: dict) -> None:
        """Store every clip compared with its account's usual views; read the date of the ones that may break out."""
        baselines: dict[str, list[dict] | None] = {}
        own: dict[str, set[str]] = {}
        details = 0
        queue = self.candidates(subject)
        queued = {e["url"] for e in queue}
        wanted = {"".join(rules.norm(q)) for q in [*subject["queries"], subject["name"]]} - {""}
        for e in queue:
            own.setdefault(_account_of(e)[0], set()).add(e["url"])
        theirs = {_account_of(e)[0] for e in queue if e.get("own")} - {""}
        aliases = _aliases(subject)
        for e in queue:  # grows below with the other clips of accounts that clip this subject
            if self.out_of_time():
                return
            if _number(e.get("view_count")) is None:
                continue  # nothing to compare: an entry listed without a view count
            account, name, page = _account_of(e)
            if page and account not in baselines:
                if (len(baselines) >= ACCOUNTS_TRIED_PER_SUBJECT
                        or sum(1 for v in baselines.values() if v) >= BASELINES_PER_SUBJECT):
                    continue
                clips_it = any(q in "".join(rules.norm(name)) for q in wanted)
                baselines[account] = self.shorts_of(account, page, None if clips_it else own.get(account))
                if clips_it:  # a clip account: compare all it lists
                    for x in baselines[account] or []:
                        url = canonical_url(str(x.get("webpage_url") or ""))
                        if _is_short(x) and url not in queued and url not in subject["footage"]:
                            queued.add(url)
                            queue.append({**x, "url": url})
            listed = baselines.get(account) or []
            if account.startswith("UC") and e["url"] not in {
                    canonical_url(str(x.get("webpage_url") or "")) for x in listed}:
                continue  # not among this account's Shorts: nothing fair to compare it with
            usual, n = rules.usual_views([x.get("view_count") for x in listed
                                          if _is_short(x) and canonical_url(str(x.get("webpage_url") or "")) != e["url"]])
            views = _number(e.get("view_count"))
            ratio = rules.breakout_ratio(views, usual)
            published, duration = _published(e), _number(e.get("duration"))
            info = e
            if ratio is not None and ratio >= rules.MIN_RATIO and (views or 0) >= rules.MIN_VIEWS and details < DETAILS_PER_SUBJECT:
                details += 1
                got = self.read(lambda: self.client.detail(e["url"]))
                if got:
                    info = {**e, **got}
                    published, duration = _published(info), _number(info.get("duration")) or duration
                    views = _number(info.get("view_count")) or views
                    ratio = rules.breakout_ratio(views, usual)
                    name = str(info.get("channel") or info.get("uploader") or name)
            if duration is not None and duration > SHORT_MAX_S:
                continue
            title = str(info.get("title") or "")
            text = f"{title}\n{info.get('description') or ''}\n{name}"
            row = {
                "id": research_store.cache_key("recipe", f"{subject['key']}|{e['url']}")[:20], "subject": subject["key"],
                "campaign_id": subject["campaign"].id if subject["campaign"] else None, "url": e["url"],
                "platform": _platform(e["url"]), "account": name,
                "account_url": (f"https://www.youtube.com/channel/{account}" if account.startswith("UC") else page), "title": title[:200],
                "thumbnail_url": _thumbnail(info, e["url"]), "views": None if views is None else int(views),
                "published_at": iso(published) if published else None, "duration_s": duration, "usual_views": usual,
                "usual_n": n, "ratio": ratio, "read_at": iso(self.now), "found_by": subject["name"][:100],
            }
            if rules.about_subject(title, name, aliases, bool(e.get("own")) or account in theirs,
                                   [str(x.get("title") or "") for x in listed]):
                row["about"] = 1  # VR18; without it the model is asked, and a stored answer is kept
            if joinpolicy.gambling_hit(text, skip_negated=False):
                row["screened"] = 0  # VR17
            store.upsert(self.conn, row)
            self.found += 1

    def breakouts_of(self, subject: str) -> list[dict]:
        got = [r for r in store.refs(self.conn, "subject=?", (subject,)) if _breakout(r, self.now)]
        return sorted(got, key=lambda r: (-rules.rank_key(r["ratio"], rules.weight(store.scores(self.conn, r["id"]))),
                                          r["url"]))

    def analyse(self, ref: dict, aliases: list[str]) -> None:
        words = self.words(ref["url"])
        if joinpolicy.gambling_hit(" ".join(w for w, _ in words), skip_negated=False):
            store.update(self.conn, ref["id"], {"screened": 0})
            return
        looked = self.look(ref["url"], self.media.measure)
        if looked is None:
            return
        signals, sheet = looked
        opening = [w for w, t in words if t < 3.0] or [w for w, _ in words[:12]]
        measured = {**signals, "hook_words": " ".join(opening)[:200]}
        duration = ref["duration_s"] or _number(signals.get("duration_seconds"))
        values: dict[str, Any] = {"measured_json": json.dumps(measured), "duration_s": duration,
                                  "analysed_at": iso(self.now)}
        if sheet and self.may_ask():
            try:
                answer, meta = self.model(_model.prompt({**ref, "duration_s": duration}, measured, aliases),
                                          _model.SCHEMA, sheet)
                cost = meta.get("cost_usd")
                self.cost = None if cost is None or self.cost is None else self.cost + float(cost)
                betting = answer.get("betting") is not False or bool(joinpolicy.gambling_hit(
                    str(answer.get("on_screen_hook") or ""), skip_negated=False))
                opinion = {k: answer.get(k) for k in _model.SCHEMA["properties"] if k not in ("betting", "about_subject")}
                if ref["about"] != 1:
                    values["about"] = 1 if answer.get("about_subject") is True else 0
                values.update(opinion_json=json.dumps(opinion), opinion_model=str(meta.get("model") or ""),
                              screened=0 if betting else 1)
            except Exception as e:  # noqa: BLE001  (VR7: the measured part is kept)
                self.warn("model did not answer", e)
        store.update(self.conn, ref["id"], values)

    def match(self, subject: dict, refs: list[dict]) -> None:
        """VR6: which moment of one of the subject's long videos each reference shows."""
        wanted = [r for r in refs if r["match_video"] is None]
        if not wanted:
            return
        longs: list[str] = []
        if subject["campaign"] is not None:
            longs += [r["source_url"] for r in self.conn.execute(
                "SELECT source_url FROM research_suggestions WHERE campaign_id=? AND kind='source' "
                "ORDER BY score DESC LIMIT ?", (subject["campaign"].id, LONG_VIDEOS_PER_SUBJECT))]
        for page in subject["long"]:
            listed = self.read(lambda: self.client.flat(page, LONG_VIDEOS_PER_SUBJECT)) or []
            longs += [canonical_url(str(e["webpage_url"])) for e in listed
                      if e.get("webpage_url") and (_number(e.get("duration")) or 0) > SHORT_MAX_S]
        short_words = {r["id"]: self.words(r["url"]) for r in wanted}
        for url in list(dict.fromkeys(longs))[: LONG_VIDEOS_PER_SUBJECT]:
            if not any(short_words.values()) or self.out_of_time():
                return
            long_words = self.words(url)
            for r in wanted:
                found = rules.match_words(short_words[r["id"]], long_words, r["duration_s"] or 0)
                if found and short_words[r["id"]]:
                    short_words[r["id"]] = []
                    store.update(self.conn, r["id"], {"match_video": url, "match_start_s": found[0],
                                                      "match_end_s": found[1], "match_share": found[2]})

    def subject(self, subject: dict) -> None:
        self.client.begin_campaign()
        self.compare(subject)
        best = self.breakouts_of(subject["key"])
        self.breakouts.update(r["id"] for r in best)
        looked = 0
        for ref in best:
            if looked >= ANALYSES_PER_SUBJECT or self.out_of_time():
                break
            if ref["screened"] == 0 or ref["about"] == 0 or ref["opinion_json"]:
                continue
            if self.model_calls >= self.opts["max_model_calls"]:
                break
            looked += 1
            self.analyse(ref, _aliases(subject))
        self.match(subject, [r for r in self.breakouts_of(subject["key"]) if r["screened"] == 1 and r["about"] == 1])
        db.kv_set(self.conn, f"recipes:last:{subject['key']}", iso(self.now))


def _breakout(row: dict, now: datetime) -> bool:
    at = parse_ts(row.get("published_at"))
    age = None if at is None else (now - _aware(at)).total_seconds() / 86400.0
    return rules.is_breakout(row.get("views"), row.get("ratio"), age)


def run(conn: sqlite3.Connection, cfg: Any, *, now: datetime | None = None, max_requests: int | None = None,
        extractor: Any = None, media: Any = None, model: Callable | None = None,
        sleep: Callable[[float], None] | None = None, clock: Callable[[], float] | None = None) -> dict:
    """Find breakout clips for every subject and read why they worked. Never raises (VR14)."""
    out: dict[str, Any] = {"status": "ok", "subjects": 0, "requests": 0, "model_calls": 0, "cost_usd": 0.0,
                           "found": 0, "breakouts": 0, "errors": 0}
    try:
        opts = settings(cfg)
        if not opts["enabled"]:
            return {**out, "status": "disabled"}
        now = _aware(now)
        store.ensure(conn)
        budget = int(opts["max_requests"])
        if max_requests is not None:
            budget = max(0, min(budget, int(max_requests)))
        p = {**research_params(cfg), "max_requests_per_run": budget, "per_campaign_requests": budget}
        client = ResearchClient(conn, cfg, extractor or _extract.default_extractor(), now=now, params=p, sleep=sleep,
                                clock=clock)
        r = _Run(conn, cfg, opts, now, client, media or _media.Media(),
                 model or (lambda text, schema, jpeg: _model.ask(cfg, text, schema, jpeg)), clock or time.monotonic,
                 budget)
        todo = subjects(conn, cfg, now)
        for i, subject in enumerate(todo):
            if r.out_of_time() or r.requests() >= budget:
                break
            try:
                # each subject gets a fair share of what is left
                r.budget = r.requests() + max(1, (budget - r.requests()) // (len(todo) - i))
                r.subject(subject)
                out["subjects"] += 1
            except Exception as e:  # noqa: BLE001  (one subject never stops the others)
                r.warn(f"subject {subject['key']} failed: {traceback.format_exc(limit=4)}", e)
        client.finish()
        out.update(requests=r.requests(), model_calls=r.model_calls, cost_usd=r.cost, found=r.found,
                   breakouts=len(r.breakouts), errors=r.errors)
        log_event(cfg, STAGE, "info", "recipes run done", **out)
    except Exception as e:  # noqa: BLE001
        out["status"] = "error"
        log_event(cfg, STAGE, "error", "recipes run failed", error=_extract.redact(repr(e))[:300])
    return out


# ---- our clips ---------------------------------------------------------------------------------------------------

def _json(text: Any) -> dict:
    try:
        got = json.loads(text or "{}")
        return got if isinstance(got, dict) else {}
    except (TypeError, ValueError):
        return {}


def _their_words(ref: dict) -> list[str]:
    measured, opinion = _json(ref.get("measured_json")), _json(ref.get("opinion_json"))
    return [t for t in (ref.get("title"), measured.get("hook_words"), opinion.get("on_screen_hook")) if t]


def _usable(conn: sqlite3.Connection, campaign: Any, cfg: Any, now: datetime) -> list[tuple[dict, float]]:
    """Screened breakouts of this campaign or its creators whose weight still allows use, best first."""
    title = " ".join(rules.norm(campaign.title))
    keys = {f"campaign:{campaign.id}"}
    keys |= {f"creator:{str(c['name']).strip().lower()}" for c in settings(cfg)["creators"]
             if not c.get("campaign_id") and f" {' '.join(rules.norm(c['name']))} " in f" {title} "}
    out = []
    for r in store.refs(conn, "screened=1 AND about=1"):
        if r["subject"] in keys and _breakout(r, now):
            w = rules.weight(store.scores(conn, r["id"]))
            if w >= rules.USE_WEIGHT:
                out.append((r, w))
    return sorted(out, key=lambda x: (-rules.rank_key(x[0]["ratio"], x[1]), x[0]["url"]))


def _intervals(segments: Any) -> list[tuple[float, float]]:
    out = []
    for s in segments or []:
        try:
            a, b = float(s["start"]), float(s["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if b > a >= 0:
            out.append((a, b))
    return out


def video_key(conn: sqlite3.Connection, sha256: str) -> str:
    from ..clip import logical_source_id

    url = origin_url(conn, sha256)
    return canonical_url(url) if url else logical_source_id(conn, sha256)


def _used_moments(conn: sqlite3.Connection, key: str) -> list[tuple[tuple[float, float], bool]]:
    """(interval, made with a recipe) of every clip of ours, not excluded, of one video."""
    recipe_clips = {r[0] for r in conn.execute("SELECT clip_id FROM recipe_uses")} if store.has_tables(conn) else set()
    keys: dict[str, str] = {}
    out = []
    # a clip stored as excluded only because new clips are being held still counts: it was recorded as made
    for r in conn.execute("SELECT id, source_sha256, status, json FROM clips"):
        if r["status"] == "excluded" and r["id"] not in recipe_clips:
            continue
        sha = str(r["source_sha256"] or "")
        if sha not in keys:
            keys[sha] = video_key(conn, sha)
        if keys[sha] == key:
            out += [(i, r["id"] in recipe_clips) for i in _intervals(_json(r["json"]).get("segments"))]
    if recipe_clips:  # recorded, and its clips row not written yet: an earlier clip of the same batch
        out += [((float(u["start_s"]), float(u["end_s"])), True) for u in conn.execute(
            "SELECT start_s, end_s FROM recipe_uses WHERE video_key=? AND start_s IS NOT NULL AND end_s IS NOT NULL "
            "AND clip_id NOT IN (SELECT id FROM clips)", (key,))]
    return out


def clip_options(conn: sqlite3.Connection, cfg: Any, campaign: Any, source: Any, options: dict,
                 now: datetime | None = None) -> tuple[dict, str | None]:
    """The engine options with the best recipe applied on top, and its id. The input on any failure (VR14)."""
    try:
        now = _aware(now)
        if (not settings(cfg)["enabled"] or source is None or not store.has_tables(conn)
                or not _works(conn, campaign, now) or options.get("music_video") or options.get("finished_edit")):
            return options, None
        usable = _usable(conn, campaign, cfg, now)
        if not usable:
            return options, None
        from ..clip import source_facts, source_offset_s

        best = usable[0][0]
        key, offset = video_key(conn, source.sha256), source_offset_s(conn, source.sha256)
        videos = {key, canonical_url(str(source_facts(conn, source.sha256).get("vod_url") or ""))} - {""}
        used = [i for i, _ in _used_moments(conn, key)]
        hints = []
        for r, w in usable:
            if r["match_video"] not in videos:
                continue
            a, b = r["match_start_s"], r["match_end_s"]
            if any(rules.same_moment((a, b), u) for u in used) or b - offset <= 0:
                continue  # already clipped: do not ask for that moment again (VR10)
            hints.append({"start_s": max(0.0, a - offset), "end_s": b - offset,
                          "weight": round(min(1.0, 0.6 * w), 3)})
        measured, opinion = _json(best["measured_json"]), _json(best["opinion_json"])
        recipe = {"duration_s": best["duration_s"], "moment_kind": opinion.get("moment_kind"),
                  "hook_type": opinion.get("hook_type"), "caption_style": opinion.get("caption_style"),
                  "silence_ratio": measured.get("silence_ratio")}
        theirs = [t[:80] for r, _ in usable[:5] for t in _their_words(r)]
        out = rules.apply_recipe(options, recipe, hints, theirs)
        return (out, best["id"]) if out != options else (options, None)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "recipe not applied", error=_extract.redact(repr(e))[:300])
        return options, None


def refuse_clip(conn: sqlite3.Connection, source: Any, campaign: Any, segments: list, overlay_text: str,
                recipe_id: str | None) -> str | None:
    """Why this new clip must not be kept (VR10, VR11), else None."""
    if recipe_id and overlay_text and store.has_tables(conn):
        theirs = [t for r in store.refs(conn) for t in _their_words(r)]
        if rules.copies_words(overlay_text, theirs):
            return "recipe: the on-screen words copy a reference clip"
    mine = _intervals(segments)
    if not mine:
        return None
    for other, was_recipe in _used_moments(conn, video_key(conn, source.sha256)):
        if (recipe_id or was_recipe) and any(rules.same_moment(i, other) for i in mine):
            return "recipe: this moment of the video was already clipped"
    return None


def record_use(conn: sqlite3.Connection, clip_id: str, recipe_id: str, campaign_id: str, key: str,
               segments: list) -> None:
    store.ensure(conn)
    spans = _intervals(segments)
    conn.execute(
        "INSERT OR IGNORE INTO recipe_uses(clip_id,recipe_id,campaign_id,video_key,start_s,end_s,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (clip_id, recipe_id, campaign_id, key, min((a for a, _ in spans), default=None),
         max((b for _, b in spans), default=None), iso()))
    conn.commit()


def _latest_views(conn: sqlite3.Connection, post_id: int) -> int | None:
    r = conn.execute("SELECT views FROM metrics WHERE post_id=? AND views IS NOT NULL ORDER BY ts DESC LIMIT 1",
                     (post_id,)).fetchone()
    return None if r is None else int(r[0])


def score_outcomes(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> int:
    """VR12. Never raises."""
    scored = 0
    try:
        if not store.has_tables(conn):
            return 0
        now = _aware(now)
        for use in conn.execute("SELECT clip_id FROM recipe_uses WHERE score IS NULL").fetchall():
            posts = conn.execute("SELECT id, account_id, posted_at FROM posts WHERE clip_id=? AND posted_at IS NOT NULL "
                                 "ORDER BY posted_at", (use["clip_id"],)).fetchall()
            for post in posts:
                at = parse_ts(post["posted_at"])
                if at is None:
                    continue
                due = _aware(at) + timedelta(hours=48)
                views = next((m["views"] for m in conn.execute(
                    "SELECT ts, views FROM metrics WHERE post_id=? AND views IS NOT NULL ORDER BY ts", (post["id"],))
                    if (t := parse_ts(m["ts"])) is not None and _aware(t) >= due), None)
                others = [_latest_views(conn, o["id"]) for o in conn.execute(
                    "SELECT id FROM posts WHERE account_id=? AND id<>? AND clip_id<>? AND posted_at IS NOT NULL",
                    (post["account_id"], post["id"], use["clip_id"]))]
                usual, _n = rules.usual_views(others)
                if views is None or not usual:
                    continue
                conn.execute("UPDATE recipe_uses SET score=?, scored_at=? WHERE clip_id=? AND score IS NULL",
                             (rules.outcome_score(views / usual), iso(now), use["clip_id"]))
                conn.commit()
                scored += 1
                break
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "outcomes not scored", error=_extract.redact(repr(e))[:300])
    return scored


def listing(conn: sqlite3.Connection, limit: int = 30, now: datetime | None = None) -> list[dict]:
    """The app's recipe cards, best first. Reads only."""
    if not store.ready(conn):
        return []
    now = _aware(now)
    cards = []
    for r in store.refs(conn, "screened=1 AND about=1"):
        if not _breakout(r, now):
            continue
        w = rules.weight(store.scores(conn, r["id"]))
        measured, opinion = _json(r["measured_json"]), _json(r["opinion_json"])
        used_by = []
        for u in conn.execute("SELECT clip_id FROM recipe_uses WHERE recipe_id=? ORDER BY created_at", (r["id"],)):
            posts = conn.execute("SELECT id, account_id, post_url FROM posts WHERE clip_id=?", (u["clip_id"],)).fetchall()
            for p in posts or [None]:
                used_by.append({"clip_id": u["clip_id"], "account": p["account_id"] if p else "",
                                "url": (p["post_url"] or "") if p else "",
                                "views": _latest_views(conn, p["id"]) if p else None})
        at = parse_ts(r["published_at"])
        cards.append((rules.rank_key(r["ratio"], w), {
            "id": r["id"], "subject": r["found_by"], "campaign_id": r["campaign_id"],
            "thumbnail_url": r["thumbnail_url"], "link": r["url"], "account": r["account"], "platform": r["platform"],
            "views": r["views"], "times_usual": None if r["ratio"] is None else round(r["ratio"], 1),
            "usual_views": r["usual_views"],
            "age_days": None if at is None else round((now - _aware(at)).total_seconds() / 86400.0, 1),
            "read_at": r["read_at"],
            "moment": None if r["match_video"] is None else
            {"video": r["match_video"], "start_s": r["match_start_s"], "end_s": r["match_end_s"]},
            "style": {"duration_s": r["duration_s"], "cuts_per_10s": measured.get("cuts_per_10s"),
                      "first_cut_s": measured.get("first_cut_seconds"), "silence_ratio": measured.get("silence_ratio"),
                      "loudness_lufs": measured.get("loudness_lufs"), "hook_words": measured.get("hook_words")},
            "opinion": None if not opinion else {
                **{k: opinion.get(k) for k in ("first_second", "on_screen_hook", "moment_kind", "caption_style",
                                               "zooms", "inserts", "sound", "why")}, "model": r["opinion_model"]},
            "weight": round(w, 3), "used_by": used_by}))
    cards.sort(key=lambda x: (-x[0], x[1]["link"]))
    return [c for _k, c in cards][: max(int(limit), 0)]
