"""One question to Gemini on Vertex with the clip engine's service account, answered as JSON.

The Gemini CLI, which the clip engine uses for text and small pictures, cuts every file it opens at 64 KiB of base64, so
a finished clip never reaches the model whole. The bot sends the file itself, and Google's own count of what it received
is the proof that the file was looked at."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

MODEL = "gemini-4-neon"
TIMEOUT_S = 240.0
TOKEN_URI = "https://oauth2.googleapis.com/token"
API = "https://aiplatform.googleapis.com/v1"
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
_TYPES: dict[str, Any] = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _account() -> dict[str, Any]:
    """The service account of the clip engine, after its spending cap (PUBLIKCLIP_GEMINI_KEY_DIR) was checked."""
    folder = os.environ.get("PUBLIKCLIP_GEMINI_KEY_DIR", "").strip()
    outside = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if folder:
        root = Path(folder).expanduser()
        cap = _load(root / "gemini_config.json").get("cap_usd", 995.0)
        spent = _load(root / "gemini_spend.json").get("usd", 0.0)
        try:
            if isinstance(cap, bool) or isinstance(spent, bool):
                raise TypeError
            cap, spent = float(cap), float(spent)
            if not (math.isfinite(cap) and math.isfinite(spent)):
                raise ValueError
        except (TypeError, ValueError):
            raise RuntimeError("Gemini spending limit is unreadable") from None
        if spent >= cap:
            raise RuntimeError("Gemini spending limit reached")
        outside = outside or str(root / "gemini-sa.json")
    account = _load(Path(outside).expanduser()) if outside else {}
    if not all(isinstance(account.get(k), str) and account[k] for k in ("project_id", "client_email", "private_key")):
        raise RuntimeError("Gemini sign-in file is missing or incomplete")
    if not re.fullmatch(r"[a-z0-9:.\-]+", account["project_id"]):
        raise RuntimeError("Gemini sign-in file is missing or incomplete")
    return account


def _der(data: bytes, at: int = 0) -> tuple[int, bytes, int]:
    """(tag, content, position after it) of the DER element at `at`."""
    tag, size = data[at], data[at + 1]
    at += 2
    if size & 0x80:
        count = size & 0x7F
        size = int.from_bytes(data[at:at + count], "big")
        at += count
    if at + size > len(data):
        raise ValueError("short key")
    return tag, data[at:at + size], at + size


def _integers(body: bytes) -> list[int]:
    found, at = [], 0
    while at < len(body):
        tag, content, at = _der(body, at)
        if tag == 2:
            found.append(int.from_bytes(content, "big"))
    return found


def _sign(message: bytes, pem: str) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256 (RS256)."""
    lines = [ln.strip() for ln in pem.strip().splitlines()]
    body = _der(base64.b64decode("".join(ln for ln in lines if ln and not ln.startswith("-----")), validate=True))[1]
    if "BEGIN PRIVATE KEY" in lines[0]:  # PKCS#8 wraps the RSA key in an octet string after the version and the algorithm
        at = 0
        for _ in range(2):
            at = _der(body, at)[2]
        body = _der(_der(body, at)[1])[1]
    _version, n, _e, d = _integers(body)[:4]
    size = (n.bit_length() + 7) // 8
    digest = _SHA256_PREFIX + hashlib.sha256(message).digest()
    padded = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(padded, "big"), d, n).to_bytes(size, "big")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _token(client: httpx.Client, account: dict[str, Any]) -> str:
    now = int(time.time())
    claims = {"iss": account["client_email"], "scope": _SCOPE, "aud": TOKEN_URI, "iat": now, "exp": now + 3600}
    unsigned = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode()) for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    try:
        signature = _sign(unsigned.encode("ascii"), account["private_key"])
    except (ValueError, IndexError, OverflowError):
        raise RuntimeError("Gemini sign-in file holds no usable key") from None
    reply = _post(client, TOKEN_URI, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                           "assertion": f"{unsigned}.{_b64(signature)}"})
    token = reply.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("Gemini check failed: the sign-in was refused")
    return token


def _post(client: httpx.Client, url: str, **kwargs: Any) -> dict[str, Any]:
    """The JSON object of the reply. A failure is told in our own words: Google's text can repeat parts of the request."""
    try:
        reply = client.post(url, **kwargs)
        payload = reply.json() if reply.status_code == 200 else None
    except httpx.TimeoutException:
        raise RuntimeError("Gemini check failed: no answer in time") from None
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("Gemini check failed: the service did not answer") from None
    if isinstance(payload, dict):
        return payload
    status = reply.status_code
    why = {400: "the request was refused", 401: "the sign-in was refused", 403: "the sign-in was refused",
           404: "the model is not available", 429: "the usage limit is reached"}.get(status, "the service did not answer")
    raise RuntimeError(f"Gemini check failed: {why} (HTTP {status})")


def _fits(value: Any, schema: dict[str, Any]) -> bool:
    """Whether `value` matches the parts of JSON schema that our questions use."""
    kind = schema.get("type")
    if kind and (not isinstance(value, _TYPES[kind]) or (isinstance(value, bool) and kind != "boolean")):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, dict):
        known = schema.get("properties") or {}
        return (all(name in value for name in schema.get("required") or ()) and not set(value) - set(known)
                and all(_fits(value[name], part) for name, part in known.items() if name in value))
    if isinstance(value, list) and "items" in schema:
        return all(_fits(item, schema["items"]) for item in value)
    return True


def _received(payload: dict[str, Any], kind: str) -> bool:
    """Whether Google counted input of this kind (IMAGE or VIDEO)."""
    usage = payload.get("usageMetadata")
    details = usage.get("promptTokensDetails") if isinstance(usage, dict) else None
    return any(isinstance(d, dict) and d.get("modality") == kind and type(d.get("tokenCount")) is int and d["tokenCount"] > 0
               for d in (details if isinstance(details, list) else []))


def ask(prompt: str, schema: dict[str, Any], *, media: tuple[str, bytes] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the JSON answer, {provider, model, cost_usd, usage}). RuntimeError when there is no complete answer of the schema,
    or when Google did not count the file that was sent."""
    account = _account()
    model = os.environ.get("PUBLIKCLIP_GEMINI_CLI_MODEL", "").strip() or MODEL
    if not re.fullmatch(r"[a-z0-9.\-]+", model):
        raise RuntimeError("Gemini model name is not valid")
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if media:
        parts.insert(0, {"inlineData": {"mimeType": media[0], "data": base64.b64encode(media[1]).decode("ascii")}})
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": schema,
                             "thinkingConfig": {"thinkingLevel": "MEDIUM"}},
    }
    url = f"{API}/projects/{account['project_id']}/locations/global/publishers/google/models/{model}:generateContent"
    with httpx.Client(timeout=TIMEOUT_S) as client:
        payload = _post(client, url, headers={"Authorization": f"Bearer {_token(client, account)}"}, json=body)
    if media and not _received(payload, media[0].split("/")[0].upper()):
        raise RuntimeError("Gemini check failed: the file did not arrive")
    try:
        candidate = payload["candidates"][0]
        if candidate["finishReason"] != "STOP":
            raise ValueError
        answer = json.loads("".join(p["text"] for p in candidate["content"]["parts"] if "text" in p and not p.get("thought")))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise RuntimeError("Gemini check failed: no complete answer") from None
    if not isinstance(answer, dict) or not _fits(answer, schema):
        raise RuntimeError("Gemini check failed: the answer does not have the requested form")
    from .campaignlogo import _usage_cost_usd

    usage = payload.get("usageMetadata")
    return answer, {"provider": "gemini-cli", "model": model, "usage": usage, "cost_usd": _usage_cost_usd(usage, model)}
