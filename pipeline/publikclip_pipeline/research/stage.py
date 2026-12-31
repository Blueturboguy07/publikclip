"""Research stage: POST /api/v1/research (+ optional GET polling) with Publik API.

Runs after ASR so both video title and transcript are available for the topic
and public context summary (SR7).

Rules enforced:
- SR1: Calls Publik API only when llm_mode == "publik". With claude, gemini,
  gemini-cli, or ollama: zero calls to /research, /social, or /search; emits
  status="skipped" with reason="own_engine" and message "Research needs Publik API".
- SR2: Research never stops a clip. 402, 404, 5xx (including 503), timeout
  (limit 240 s), and not_enough_evidence skip the step with one plain reason
  and clipping goes on. Only 402 includes top_up_url.
- SR3: At most one paid research per job (even on resume or retry). Sends a
  deterministic Idempotency-Key header on POST. Reuses the answer for the same
  topic for 24 hours with zero extra calls.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .. import config
from ..jobs.queue import Stage, StageContext, read_checkpoint, read_json_compat, whole_file
from ..scoring import llm as llm_mod
from .brief import (
    DEFAULT_MAX_MICROS,
    DEFAULT_PLATFORMS,
    build_request_payload,
    collect_own_handles,
    validate_brief,
)

RESEARCH_PATH = "/research"  # below the gateway root, which already ends in /api/v1
DEFAULT_TIMEOUT_S = 240.0
DEFAULT_POLL_S = 1.5
MAX_POLL_S = 3.0
TOPIC_CACHE_TTL_S = 24 * 60 * 60

_STEP_PROGRESS: dict[str, tuple[float, str]] = {
    "searching": (0.25, "Searching live Instagram and TikTok videos..."),
    "reading": (0.55, "Reading what works on this topic..."),
    "writing": (0.85, "Writing the research brief..."),
    "done": (1.0, "Research ready"),
}


def research_api_base(base_url: str | None) -> str:
    """Gateway root URL (…/api/v1) without the Gemini dialect suffix; a bare site address gets /api/v1."""
    base = (base_url or llm_mod.PUBLIK_BASE_URL).rstrip("/")
    if base.endswith(llm_mod.PUBLIK_DIALECT_PATH):
        base = base[: -len(llm_mod.PUBLIK_DIALECT_PATH)].rstrip("/")
    return base if base.endswith("/api/v1") else base + "/api/v1"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _safe_top_up_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or any(ch.isspace() for ch in url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return url
    if scheme == "http" and host in ("127.0.0.1", "localhost"):
        return url
    return None


def _charge_from(body: dict[str, Any], res: httpx.Response | None = None) -> int:
    raw = body.get("charge_micros")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0, int(raw))
    if res is not None:
        hdr = str(res.headers.get("x-publik-charge-micros") or "").strip()
        if hdr.isdigit():
            return int(hdr)
    return 0


def _topic_cache_dir() -> Path:
    override = os.environ.get("PUBLIKCLIP_RESEARCH_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return config.home_dir() / "research_cache"


def _topic_cache_key(topic: str, platforms: list[str]) -> str:
    norm_topic = " ".join(str(topic or "").lower().split())
    norm_plats = ",".join(sorted(str(p).lower() for p in platforms))
    return hashlib.sha256(f"{norm_topic}|{norm_plats}".encode("utf-8")).hexdigest()[:32]


def _try_lock(fh: Any) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def _topic_lock(topic: str, platforms: list[str], wait_s: float) -> Iterator[None]:
    """SR3: two jobs on one topic at once pay once; the second waits, then finds the cached answer.

    The system drops the lock when its process ends. No lock (folder not writable, wait over): go on without it.
    """
    fh = None
    try:
        cache_dir = _topic_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        fh = open(cache_dir / f"{_topic_cache_key(topic, platforms)}.lock", "a+b")
        fh.seek(0)
        until = time.monotonic() + wait_s
        while not _try_lock(fh) and time.monotonic() < until:
            time.sleep(0.2)
    except OSError:
        pass
    try:
        yield
    finally:
        if fh is not None:
            fh.close()


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _read_topic_cache(topic: str, platforms: list[str]) -> dict[str, Any] | None:
    """SR3: reuse a valid cached research result for the same topic for 24 hours."""
    path = _topic_cache_dir() / f"{_topic_cache_key(topic, platforms)}.json"
    if not path.is_file():
        return None
    try:
        entry = read_json_compat(path)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    cached_at = entry.get("cached_at")
    if not isinstance(cached_at, (int, float)):
        return None
    now = time.time()
    if now - float(cached_at) >= TOPIC_CACHE_TTL_S:
        return None
    data = entry.get("data")
    if not isinstance(data, dict):
        return None
    exp_ts = _parse_iso_ts(data.get("expires_at"))
    if exp_ts is not None and now >= exp_ts:
        return None
    status = str(data.get("status") or "").strip().lower()
    if status == "done":
        vb = validate_brief(data.get("brief"))
        if vb is None:
            return None
        reused = dict(data)
        reused["brief"] = vb
        reused["charge_micros"] = 0
        reused["reused"] = True
        reused["cached_from_topic"] = True
        return reused
    if status == "skipped" and data.get("reason") == "not_enough_evidence":
        reused = dict(data)
        reused["brief"] = None
        reused["charge_micros"] = 0
        reused["reused"] = True
        reused["cached_from_topic"] = True
        return reused
    return None


def _write_topic_cache(topic: str, platforms: list[str], data: dict[str, Any]) -> None:
    """Atomically store a completed research answer for 24h topic reuse (SR3)."""
    status = str(data.get("status") or "").strip().lower()
    cacheable = (status == "done" and validate_brief(data.get("brief")) is not None) or (
        status == "skipped" and data.get("reason") == "not_enough_evidence"
    )
    if not cacheable:
        return
    try:
        cache_dir = _topic_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"{_topic_cache_key(topic, platforms)}.json"
        tmp = path.with_suffix(".json.tmp")
        envelope = {"cached_at": time.time(), "topic": topic, "platforms": platforms, "data": data}
        tmp.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _try_reuse_checkpoint(path_str: str | None, llm_mode: str) -> dict[str, Any] | None:
    """Reuse an already-completed research.json from a prior bot run for the same source (SR3)."""
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_file():
        return None
    try:
        raw = read_json_compat(p)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    status = str(data.get("status") or "").strip().lower()
    charge = int(data.get("charge_micros") or 0) if isinstance(data.get("charge_micros"), (int, float)) else 0
    if status == "done" and validate_brief(data.get("brief")) is not None:
        reused = dict(data)
        reused["brief"] = validate_brief(data.get("brief"))
        reused["charge_micros"] = 0
        reused["reused"] = True
        return reused
    if (status == "skipped" and data.get("reason") == "not_enough_evidence") or charge > 0:
        reused = dict(data)
        reused["charge_micros"] = 0
        reused["reused"] = True
        return reused
    if status == "skipped" and data.get("reason") == "own_engine" and llm_mode != "publik":
        return dict(data)
    return None


def idempotency_key_for(job_id: str, topic: str) -> str:
    """Deterministic Idempotency-Key matching ^[A-Za-z0-9_:.-]{1,128}$ (SR3)."""
    h = hashlib.sha256(f"research:{job_id}:{topic}".encode("utf-8")).hexdigest()
    return f"pk_res_{h[:40]}"


def _record_status_safe(res: httpx.Response, extra: dict[str, Any] | None = None) -> None:
    try:
        llm_mod._record_publik_status(res, extra)
    except Exception:  # noqa: BLE001
        pass


def _finalize_body(
    body: dict[str, Any],
    topic: str,
    platforms: list[str],
    res: httpx.Response | None,
    ctx: StageContext,
) -> dict[str, Any]:
    status = str(body.get("status") or "").strip().lower()
    charge = _charge_from(body, res)
    base: dict[str, Any] = {
        "id": body.get("id"),
        "object": "research",
        "llm_mode": "publik",
        "topic": str(body.get("topic") or topic),
        "charge_micros": charge,
        "created_at": body.get("created_at"),
        "expires_at": body.get("expires_at"),
    }
    if status == "done":
        vb = validate_brief(body.get("brief"))
        if vb is None:
            ctx.emit(
                1.0,
                "Research response was incomplete. Continuing without it.",
                status="skipped",
                step="done",
                reason="invalid_brief",
                has_brief=False,
            )
            return {
                **base,
                "status": "skipped",
                "step": "done",
                "reason": "invalid_brief",
                "brief": None,
            }
        n_refs = len(vb["references"])
        result = {**base, "status": "done", "step": "done", "brief": vb}
        _write_topic_cache(topic, platforms, result)
        ctx.emit(
            1.0,
            f"Researched {n_refs} videos",
            status="done",
            step="done",
            charge_micros=charge,
            ref_count=n_refs,
            has_brief=True,
            summary=vb.get("summary", ""),
        )
        return result

    if status == "not_enough_evidence":
        result = {
            **base,
            "status": "skipped",
            "step": "done",
            "reason": "not_enough_evidence",
            "brief": None,
        }
        _write_topic_cache(topic, platforms, result)
        ctx.emit(
            1.0,
            "Not enough recent videos on this topic. Continuing without it.",
            status="skipped",
            step="done",
            reason="not_enough_evidence",
            charge_micros=charge,
            has_brief=False,
        )
        return result

    reason = str(body.get("reason") or body.get("error") or "server_failed").strip()
    ctx.emit(
        1.0,
        "Research could not finish. Continuing without it.",
        status="failed",
        step="done",
        reason=reason,
        has_brief=False,
    )
    return {
        **base,
        "status": "failed",
        "step": "done",
        "reason": reason,
        "server_result": True,
        "brief": None,
    }


def _handle_http_error(
    res: httpx.Response,
    topic: str,
    ctx: StageContext,
) -> dict[str, Any]:
    code = res.status_code
    err_body: dict[str, Any] = {}
    try:
        parsed = res.json()
        if isinstance(parsed, dict):
            err_body = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
    except Exception:  # noqa: BLE001
        err_body = {}

    if code == 402:
        top_up = _safe_top_up_url(err_body.get("top_up_url"))
        _record_status_safe(
            res,
            {
                "needs_credit": True,
                "top_up_url": top_up,
                "claim_state": err_body.get("claim_state"),
                "message": str(err_body.get("message") or "").strip() or None,
            },
        )
        msg = "Not enough Publik credit for research. Continuing without it."
        ctx.emit(
            1.0,
            msg,
            status="skipped",
            step="done",
            reason="no_credit",
            http_status=402,
            top_up_url=top_up,
            has_brief=False,
        )
        out: dict[str, Any] = {
            "object": "research",
            "status": "skipped",
            "step": "done",
            "reason": "no_credit",
            "http_status": 402,
            "llm_mode": "publik",
            "topic": topic,
            "brief": None,
            "charge_micros": 0,
        }
        if top_up:
            out["top_up_url"] = top_up
        return out

    if code == 404:
        msg = "Research is not available yet. Continuing without it."
        ctx.emit(
            1.0,
            msg,
            status="skipped",
            step="done",
            reason="not_deployed",
            http_status=404,
            has_brief=False,
        )
        return {
            "object": "research",
            "status": "skipped",
            "step": "done",
            "reason": "not_deployed",
            "http_status": 404,
            "llm_mode": "publik",
            "topic": topic,
            "brief": None,
            "charge_micros": 0,
        }

    if code == 503:
        msg = "Research service is temporarily unavailable. Continuing without it."
        ctx.emit(
            1.0,
            msg,
            status="skipped",
            step="done",
            reason="service_unavailable",
            http_status=503,
            has_brief=False,
        )
        return {
            "object": "research",
            "status": "skipped",
            "step": "done",
            "reason": "service_unavailable",
            "http_status": 503,
            "llm_mode": "publik",
            "topic": topic,
            "brief": None,
            "charge_micros": 0,
        }

    if code >= 500:
        msg = "Research service hit an error. Continuing without it."
        ctx.emit(
            1.0,
            msg,
            status="skipped",
            step="done",
            reason="server_error",
            http_status=code,
            has_brief=False,
        )
        return {
            "object": "research",
            "status": "skipped",
            "step": "done",
            "reason": "server_error",
            "http_status": code,
            "llm_mode": "publik",
            "topic": topic,
            "brief": None,
            "charge_micros": 0,
        }

    if code in (401, 403):
        _record_status_safe(
            res,
            {
                "disconnected": True,
                "reprovision": code == 401 or bool(err_body.get("reprovision")),
                "error_type": err_body.get("type"),
            },
        )
        msg = "Publik API sign-in needs attention. Continuing without research."
        ctx.emit(
            1.0,
            msg,
            status="skipped",
            step="done",
            reason="auth_error",
            http_status=code,
            has_brief=False,
        )
        return {
            "object": "research",
            "status": "skipped",
            "step": "done",
            "reason": "auth_error",
            "http_status": code,
            "llm_mode": "publik",
            "topic": topic,
            "brief": None,
            "charge_micros": 0,
        }

    msg = f"Research request rejected ({code}). Continuing without it."
    ctx.emit(
        1.0,
        msg,
        status="skipped",
        step="done",
        reason="request_error",
        http_status=code,
        has_brief=False,
    )
    return {
        "object": "research",
        "status": "skipped",
        "step": "done",
        "reason": "request_error",
        "http_status": code,
        "llm_mode": "publik",
        "topic": topic,
        "brief": None,
        "charge_micros": 0,
    }


class ResearchStage(Stage):
    name = "research"
    schema_version = 1

    def artifacts_ok(self, ctx: StageContext, data: dict) -> bool:
        unresolved_connection_failure = (
            ctx.job.status != "done"
            and data.get("status") == "failed"
            and data.get("reason") == "network_error"
            and data.get("charge_micros") == 0
            and not data.get("server_result")
        )
        return not unresolved_connection_failure

    def run(self, ctx: StageContext) -> dict[str, Any]:
        existing = read_checkpoint(ctx.job, self.name, self.schema_version)
        if existing is not None and self.artifacts_ok(ctx, existing):
            ctx.emit(
                1.0,
                "Reused saved research",
                status=existing.get("status", "done"),
                step="done",
                reason=existing.get("reason"),
                top_up_url=existing.get("top_up_url"),
                has_brief=bool(existing.get("brief")),
                reused=True,
            )
            return existing

        llm_mode = str(ctx.settings.llm_mode or "publik").strip().lower()
        prior = ctx.prior or {}
        ingest = prior.get("ingest") or {}
        asr = prior.get("asr") or {}
        segments = asr.get("segments") if isinstance(asr, dict) else []
        title = ingest.get("title") if isinstance(ingest, dict) else ""

        ac_opts = ctx.settings.autoclip if isinstance(ctx.settings.autoclip, dict) else {}
        reused = _try_reuse_checkpoint(ac_opts.get("research_checkpoint"), llm_mode)
        if reused is not None:
            n_refs = len((reused.get("brief") or {}).get("references") or [])
            ctx.emit(
                1.0,
                f"Reused research ({n_refs} videos)" if n_refs else "Reused research",
                status=reused.get("status", "done"),
                step="done",
                reason=reused.get("reason"),
                charge_micros=0,
                ref_count=n_refs,
                has_brief=bool(reused.get("brief")),
                reused=True,
            )
            return reused

        cred = llm_mod.publik_credential() if llm_mode == "publik" else None
        own_handles = collect_own_handles(ac_opts, cred)
        biz_context_str = ""
        from ..context import format_research_business_context, is_bot_or_campaign_run, load_context

        if not is_bot_or_campaign_run(ctx.settings):
            biz_sources = load_context().get("sources") or []
            if biz_sources:
                biz_context_str, merged_handles = format_research_business_context(biz_sources, own_handles)
                own_handles = tuple(merged_handles)
        payload = build_request_payload(
            title,
            segments if isinstance(segments, list) else [],
            own_handles=own_handles,
            platforms=DEFAULT_PLATFORMS,
            max_micros=DEFAULT_MAX_MICROS,
            business_context=biz_context_str,
        )
        if existing and existing.get("topic"):
            payload["topic"] = existing["topic"]

        # SR1: own key, own agent, or Ollama -> zero calls to /research, /social, or /search.
        if llm_mode != "publik":
            ctx.emit(
                1.0,
                "Research needs Publik API",
                status="skipped",
                step="done",
                reason="own_engine",
                llm_mode=llm_mode,
                topic=payload["topic"],
                has_brief=False,
            )
            return {
                "object": "research",
                "status": "skipped",
                "step": "done",
                "reason": "own_engine",
                "llm_mode": llm_mode,
                "topic": payload["topic"],
                "brief": None,
                "charge_micros": 0,
            }

        request_path = ctx.job_dir / "research-request.json"
        has_request = request_path.exists()
        if has_request:
            try:
                request = read_json_compat(request_path)
                base = research_api_base((cred or {}).get("base_url"))
                if (
                    request["base"] == base
                    and isinstance(request["payload"], dict)
                    and isinstance(request["payload"].get("topic"), str)
                    and isinstance(request["payload"].get("platforms"), list)
                ):
                    payload = request["payload"]
                else:
                    raise ValueError("Research service changed")
            except (OSError, ValueError, KeyError, TypeError):
                return self._request_failure(ctx, payload, "request_error")
        else:
            # SR3: reuse a fresh topic before submitting a new request.
            topic_cached = self._from_topic_cache(ctx, payload)
            if topic_cached is not None:
                return topic_cached

        if not cred or not str(cred.get("key") or "").strip():
            ctx.emit(
                1.0,
                "Publik API not signed in. Continuing without research.",
                status="skipped",
                step="done",
                reason="no_credential",
                topic=payload["topic"],
                has_brief=False,
            )
            return {
                "object": "research",
                "status": "skipped",
                "step": "done",
                "reason": "no_credential",
                "llm_mode": "publik",
                "topic": payload["topic"],
                "brief": None,
                "charge_micros": 0,
            }

        timeout_s = _env_float("PUBLIKCLIP_RESEARCH_TIMEOUT_S", DEFAULT_TIMEOUT_S)
        with _topic_lock(payload["topic"], list(payload["platforms"]), timeout_s):
            if not has_request:
                topic_cached = self._from_topic_cache(ctx, payload)
                if topic_cached is not None:
                    return topic_cached
            return self._ask(ctx, payload, cred, timeout_s)

    def _from_topic_cache(self, ctx: StageContext, payload: dict[str, Any]) -> dict[str, Any] | None:
        topic_cached = _read_topic_cache(payload["topic"], list(payload["platforms"]))
        if topic_cached is not None:
            n_refs = len((topic_cached.get("brief") or {}).get("references") or [])
            ctx.emit(
                1.0,
                f"Reused recent research ({n_refs} videos)" if n_refs else "Reused recent research",
                status=topic_cached.get("status", "done"),
                step="done",
                reason=topic_cached.get("reason"),
                charge_micros=0,
                ref_count=n_refs,
                has_brief=bool(topic_cached.get("brief")),
                reused=True,
                cached_from_topic=True,
            )
        return topic_cached

    def _ask(self, ctx: StageContext, payload: dict[str, Any], cred: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        key = str(cred["key"]).strip()
        base = research_api_base(cred.get("base_url"))
        post_url = f"{base}{RESEARCH_PATH}"
        idem_key = idempotency_key_for(ctx.job.id, payload["topic"])
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idem_key,
        }
        poll_s = _env_float("PUBLIKCLIP_RESEARCH_POLL_S", DEFAULT_POLL_S)
        deadline = time.monotonic() + timeout_s
        request_path = ctx.job_dir / "research-request.json"
        key_fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
        receipt = {
            "base": base, "payload": payload, "id": "", "charge_micros": 0,
            "key_fingerprint": key_fingerprint,
        }

        def save_receipt() -> None:
            with whole_file(request_path) as tmp:
                tmp.write_text(json.dumps(receipt), encoding="utf-8")

        ctx.emit(
            0.05,
            "Researching what works...",
            status="running",
            step="searching",
            topic=payload["topic"],
        )

        try:
            with httpx.Client(timeout=min(timeout_s, 240.0)) as client:
                if request_path.exists():
                    receipt = read_json_compat(request_path)
                    if receipt["base"] != base or receipt["payload"] != payload:
                        return self._request_failure(ctx, payload, "request_error")
                else:
                    save_receipt()
                poll_headers = {"Authorization": f"Bearer {key}"}
                if receipt.get("key_fingerprint") != key_fingerprint:
                    return self._request_failure(ctx, payload, "request_error", receipt["charge_micros"])
                run_id = receipt["id"]
                if run_id:
                    res = client.get(f"{post_url}/{run_id}", headers=poll_headers)
                else:
                    if receipt.get("charge_micros", 0) > 0:
                        return self._request_failure(ctx, payload, "request_error", receipt["charge_micros"])
                    res = client.post(post_url, headers=headers, json=payload)
                if res.status_code not in (200, 202):
                    return {**_handle_http_error(res, payload["topic"], ctx), "charge_micros": receipt["charge_micros"]}

                _record_status_safe(res)
                try:
                    body = res.json()
                except Exception:  # noqa: BLE001
                    body = None
                if not isinstance(body, dict):
                    ctx.emit(
                        1.0,
                        "Research response was unreadable. Continuing without it.",
                        status="failed",
                        step="done",
                        reason="invalid_json",
                        has_brief=False,
                    )
                    return {
                        "object": "research",
                        "status": "failed",
                        "step": "done",
                        "reason": "invalid_json",
                        "llm_mode": "publik",
                        "topic": payload["topic"],
                        "brief": None,
                        "charge_micros": max(receipt["charge_micros"], _charge_from({}, res)),
                    }

                charge = max(receipt["charge_micros"], _charge_from(body, res))
                run_id = run_id or str(body.get("id") or "").strip()
                receipt.update(id=run_id, charge_micros=charge)
                if run_id or charge:
                    save_receipt()
                body["charge_micros"] = charge
                status = str(body.get("status") or "").strip().lower()
                if res.status_code == 200 and status != "running":
                    return _finalize_body(body, payload["topic"], list(payload["platforms"]), res, ctx)

                if not run_id:
                    return _finalize_body(body, payload["topic"], list(payload["platforms"]), res, ctx)

                poll_url = f"{post_url}/{run_id}"
                last_step = ""
                delay = poll_s

                while time.monotonic() < deadline:
                    step = str(body.get("step") or "").strip().lower()
                    if step and step != last_step and step in _STEP_PROGRESS:
                        frac, msg = _STEP_PROGRESS[step]
                        ctx.emit(frac, msg, status="running", step=step, topic=payload["topic"])
                        last_step = step

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(delay, remaining))
                    delay = min(MAX_POLL_S, delay * 1.15)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break

                    poll_res = client.get(
                        poll_url,
                        headers=poll_headers,
                        timeout=min(30.0, remaining),
                    )
                    if poll_res.status_code != 200:
                        return {**_handle_http_error(poll_res, payload["topic"], ctx), "charge_micros": receipt["charge_micros"]}
                    _record_status_safe(poll_res)
                    try:
                        body = poll_res.json()
                    except Exception:  # noqa: BLE001
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    charge = max(receipt["charge_micros"], _charge_from(body, poll_res))
                    if charge != receipt["charge_micros"]:
                        receipt["charge_micros"] = charge
                        save_receipt()
                    body["charge_micros"] = charge
                    status = str(body.get("status") or "").strip().lower()
                    if status != "running":
                        return _finalize_body(body, payload["topic"], list(payload["platforms"]), poll_res, ctx)

                # SR2: 240 s timeout skips cleanly and clipping goes on.
                ctx.emit(
                    1.0,
                    "Research took too long. Continuing without it.",
                    status="skipped",
                    step="done",
                    reason="timeout",
                    topic=payload["topic"],
                    has_brief=False,
                )
                return {
                    "id": run_id,
                    "object": "research",
                    "status": "skipped",
                    "step": "done",
                    "reason": "timeout",
                    "llm_mode": "publik",
                    "topic": payload["topic"],
                    "brief": None,
                    "charge_micros": receipt["charge_micros"],
                }

        except httpx.TimeoutException:
            ctx.emit(
                1.0,
                "Research took too long. Continuing without it.",
                status="skipped",
                step="done",
                reason="timeout",
                topic=payload["topic"],
                has_brief=False,
            )
            return {
                "object": "research",
                "status": "skipped",
                "step": "done",
                "reason": "timeout",
                "llm_mode": "publik",
                "topic": payload["topic"],
                "brief": None,
                "charge_micros": receipt["charge_micros"],
            }
        except httpx.TransportError:
            return self._request_failure(ctx, payload, "network_error", receipt["charge_micros"])
        except Exception:  # noqa: BLE001 - SR2: research never stops a clip
            return self._request_failure(ctx, payload, "request_error", receipt.get("charge_micros", 0))

    def _request_failure(
        self, ctx: StageContext, payload: dict[str, Any], reason: str, charge: int = 0,
    ) -> dict[str, Any]:
        message = (
            "Research could not connect. Continuing without it."
            if reason == "network_error"
            else "Research could not finish. Continuing without it."
        )
        ctx.emit(1.0, message, status="failed", step="done", reason=reason, has_brief=False)
        return {
            "object": "research",
            "status": "failed",
            "step": "done",
            "reason": reason,
            "llm_mode": "publik",
            "topic": payload["topic"],
            "brief": None,
            "charge_micros": charge,
        }
