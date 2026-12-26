"""Chrome profile cookie & bearer token extraction + injectable HTTP adapter.

Fast path reads a zero-lock copy of the profile's Cookies SQLite file. When cookies are missing
or expired and browser hydration is required, opens the LOCKED real persistent profile (never a
discarded temp clone) and polls for SPA hydration so single-use rotating refresh tokens persist
cleanly back to disk.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .. import connections

_CHROME_EPOCH_OFFSET_S = 11_644_473_600  # seconds between 1601-01-01 and 1970-01-01
DEFAULT_HYDRATE_TIMEOUT_MS = 8000
DEFAULT_LOCK_TIMEOUT_S = 5.0


def infer_platform_from_url(post_url: str | None) -> str:
    host = (urlparse(str(post_url or "")).hostname or "").lower()
    if "instagram.com" in host:
        return "instagram"
    if "tiktok.com" in host:
        return "tiktok"
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "x.com" in host or "twitter.com" in host:
        return "x"
    return ""


_COOKIE_REL_PATHS: tuple[Path, ...] = (
    Path("Default") / "Network" / "Cookies",
    Path("Default") / "Cookies",
    Path("Network") / "Cookies",
    Path("Cookies"),
)


def _try_copy_file(src: Path, dst: Path) -> bool:
    """Best-effort file copy resilient to Windows Chrome file locks (WinError 32 / PermissionError)."""
    try:
        shutil.copy2(src, dst)
        return True
    except (PermissionError, OSError):
        try:
            shutil.copyfile(src, dst)
            return True
        except (PermissionError, OSError):
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def _copy_cookie_files_readonly(profile_dir: Path) -> tuple[Path, list[Path]]:
    """Copy only Local State + Cookies SQLite files to a tiny temp folder for zero-lock SQLite inspection."""
    tmp = Path(tempfile.mkdtemp(prefix="autoclip-cookies-"))
    copied: list[Path] = []
    try:
        local_state = profile_dir / "Local State"
        try:
            if local_state.is_file():
                _try_copy_file(local_state, tmp / "Local State")
        except OSError:
            pass
        for rel in _COOKIE_REL_PATHS:
            src = profile_dir / rel
            try:
                if not src.is_file():
                    continue
            except OSError:
                continue
            dst = tmp / "__".join(rel.parts)
            if _try_copy_file(src, dst):
                for suffix in ("-wal", "-shm"):
                    sidecar = src.parent / f"{src.name}{suffix}"
                    try:
                        if sidecar.is_file():
                            _try_copy_file(sidecar, tmp / f"{dst.name}{suffix}")
                    except OSError:
                        pass
                copied.append(dst)
    except (PermissionError, OSError):
        pass
    return tmp, copied


def _open_cookie_db_readonly(db_file: Path, *, immutable: bool = False) -> sqlite3.Connection:
    uri = db_file.resolve().as_uri()
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return sqlite3.connect(f"{uri}?{query}", uri=True)


def _try_decrypt_windows_dpapi(encrypted_value: bytes, local_state_path: Path) -> str | None:
    if os.name != "nt" or not encrypted_value or not local_state_path.is_file():
        return None
    try:
        raw = json.loads(local_state_path.read_text(encoding="utf-8"))
        enc_key_b64 = ((raw.get("os_crypt") or {}).get("encrypted_key")) or ""
        if not enc_key_b64:
            return None
        enc_key = base64.b64decode(enc_key_b64)
        if enc_key.startswith(b"DPAPI"):
            enc_key = enc_key[5:]
        import ctypes
        import ctypes.wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(enc_key, len(enc_key))
        blob_in = DATA_BLOB(len(enc_key), buf)
        blob_out = DATA_BLOB()
        if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        ):
            return None
        master_key = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
        if encrypted_value[:3] in (b"v10", b"v11", b"v20"):
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            nonce = encrypted_value[3:15]
            ct = encrypted_value[15:]
            pt = AESGCM(master_key).decrypt(nonce, ct, None)
            # Chrome >= 130 prefixes 32-byte domain hash on v20 cookies
            if encrypted_value[:3] == b"v20" and len(pt) > 32:
                pt = pt[32:]
            return pt.decode("utf-8", errors="ignore").strip() or None
    except Exception:
        return None
    return None


def _read_cookie_sqlite(profile_dir: Path, host_suffix: str, cookie_names: tuple[str, ...]) -> dict[str, str]:
    if not cookie_names:
        return {}
    tmp: Path | None = None
    found: dict[str, str] = {}
    chrome_now_us = int((time.time() + _CHROME_EPOCH_OFFSET_S) * 1_000_000)
    try:
        tmp, dbs = _copy_cookie_files_readonly(profile_dir)
        local_state = tmp / "Local State"
        if not local_state.is_file():
            local_state = profile_dir / "Local State"

        copied_names = {p.name for p in dbs}
        candidates: list[tuple[Path, bool]] = [(db_file, False) for db_file in dbs]
        # Any Cookies SQLite file that could not be copied (e.g. Windows Chrome WinError 32 lock)
        # is attempted via SQLite immutable read-only URI as a fallback before degrading to {}.
        for rel in _COOKIE_REL_PATHS:
            dst_name = "__".join(rel.parts)
            if dst_name in copied_names:
                continue
            src = profile_dir / rel
            try:
                if src.is_file():
                    candidates.append((src, True))
            except OSError:
                continue

        placeholders = ",".join("?" for _ in cookie_names)
        for db_file, immutable in candidates:
            rows = None
            attempts = (True,) if immutable else (False, True)
            for use_immutable in attempts:
                conn: sqlite3.Connection | None = None
                try:
                    conn = _open_cookie_db_readonly(db_file, immutable=use_immutable)
                    cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(cookies)").fetchall()}
                    has_expires = "expires_utc" in cols
                    if has_expires:
                        rows = conn.execute(
                            f"SELECT name, value, encrypted_value, expires_utc FROM cookies "
                            f"WHERE host_key LIKE ? AND name IN ({placeholders}) "
                            f"ORDER BY last_access_utc DESC",
                            (f"%{host_suffix}", *cookie_names),
                        ).fetchall()
                    else:
                        rows = [
                            (*row, 0)
                            for row in conn.execute(
                                f"SELECT name, value, encrypted_value FROM cookies "
                                f"WHERE host_key LIKE ? AND name IN ({placeholders}) "
                                f"ORDER BY last_access_utc DESC",
                                (f"%{host_suffix}", *cookie_names),
                            ).fetchall()
                        ]
                    break
                except (PermissionError, OSError, sqlite3.Error):
                    continue
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            if not rows:
                continue
            for name, val, enc_val, expires_utc in rows:
                if name in found:
                    continue
                if isinstance(expires_utc, (int, float)) and expires_utc > 0 and expires_utc <= chrome_now_us:
                    continue  # expired cookie: skip so browser hydration refreshes it on the real profile
                if isinstance(val, str) and val.strip():
                    found[str(name)] = val.strip()
                elif isinstance(enc_val, (bytes, bytearray)) and enc_val:
                    dec = _try_decrypt_windows_dpapi(bytes(enc_val), local_state)
                    if dec:
                        found[str(name)] = dec
    except (PermissionError, OSError, sqlite3.Error):
        return found
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    return found


def extract_marketplace_auth(
    cfg: Any,
    marketplace: str,
    *,
    host_suffix: str,
    cookie_names: tuple[str, ...],
    probe_url: str,
    hydrate_timeout_ms: int = DEFAULT_HYDRATE_TIMEOUT_MS,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    opener: Callable[..., Any] | None = None,
) -> dict[str, str] | None:
    """Extract auth cookies and/or intercepted Bearer token for `marketplace`.

    1. Fast non-mutating SQLite cookie lookup (zero browser launch, zero lock).
    2. When missing/expired, opens the LOCKED real persistent profile (never a discarded temp clone)
       and polls up to `hydrate_timeout_ms` so refreshed session tokens & rotated single-use
       refresh tokens persist cleanly to disk. If the profile is busy/locked, returns `None` cleanly.
    """
    pdir = Path(connections.profile_dir_for(cfg, marketplace))
    if not pdir.is_dir():
        return None
    has_profile_data = any(
        (pdir / rel).exists()
        for rel in ("Default", "Local State", "Cookies", "Network")
    )
    if not has_profile_data:
        return None

    cookies = _read_cookie_sqlite(pdir, host_suffix, cookie_names)
    if any(cookies.get(n) for n in cookie_names):
        return cookies

    # Fallback: hydrate directly on the locked real persistent profile so rotating refresh_tokens persist.
    from .session_keepalive import refresh_marketplace_session

    res = refresh_marketplace_session(
        marketplace,
        pdir,
        cfg=cfg,
        headless=True,
        hydrate_timeout_ms=hydrate_timeout_ms,
        attempt_google_oauth=False,
        lock_timeout_s=lock_timeout_s,
        opener=opener,
        host_suffix=host_suffix,
        cookie_names=cookie_names,
        probe_url=probe_url,
    )
    if res.ok and isinstance(res.auth, dict) and res.auth:
        return dict(res.auth)
    return None


class JsonApiAdapter:
    """Uniform wrapper over either `httpx.Client` or a duck-typed test client with `.get`/`.post`."""

    def __init__(self, client: Any, base_url: str, default_headers: dict[str, str] | None = None) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._headers = dict(default_headers or {})

    def _full_url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return f"{self._base_url}/{path_or_url.lstrip('/')}"

    def set_bearer(self, token: str) -> None:
        self._headers["Authorization"] = f"Bearer {token}"

    def request_json(
        self,
        method: str,
        path_or_url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        url = self._full_url(path_or_url)
        merged_headers = {"Accept": "application/json", **self._headers, **(headers or {})}
        fn = getattr(self._client, method.lower(), None)
        if fn is None:
            raise RuntimeError(f"client has no {method.lower()} method")

        kw: dict[str, Any] = {}
        if json_body is not None:
            kw["json"] = json_body
        if isinstance(self._client, httpx.Client):
            kw["headers"] = merged_headers
            resp = fn(url, **kw)
        else:
            # Duck-typed test mock: try passing headers if accepted, else call with (url, json=...) or (path, json=...)
            try:
                resp = fn(url, headers=merged_headers, **kw)
            except TypeError:
                try:
                    resp = fn(url, **kw)
                except KeyError:
                    resp = fn(path_or_url, **kw)

        if isinstance(resp, tuple) and len(resp) == 2 and isinstance(resp[0], int):
            return resp[0], resp[1]
        if hasattr(resp, "status_code"):
            status = int(resp.status_code)
            try:
                body = resp.json()
            except Exception:
                body = getattr(resp, "text", "")
            return status, body
        return 200, resp
