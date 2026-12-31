"""Local account sign-in and resumable marketplace setup. Progress never carries credentials."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from . import connect_browser as web, connect_market as markets, connections, signin
from .config import iso, load
from .post import browser

LIVE = {"signing_in", "code_needed", "needs_you", "tab_open"}
SESSION = re.compile(r"[a-f0-9-]{36}")
HANDLE = re.compile(r"@?[A-Za-z0-9._-]{1,80}")
DEADLINE_S = 600
INPUT_LIMIT = 8192


def _note_failure(cfg, target, error) -> None:
    """Keep the kind of error and where it happened, never its text: that can hold typed details or an address."""
    try:
        tb, where = error.__traceback__, ""
        while tb is not None:
            if Path(tb.tb_frame.f_code.co_filename).parent == Path(__file__).parent:
                where = f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
            tb = tb.tb_next
        log = cfg.home / "logs" / "connect-errors.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{iso()} {target} {type(error).__name__} {where}\n")
    except OSError:
        pass


def _root(cfg):
    return cfg.home / "connect_setup"


def _attempt(cfg, session):
    return _root(cfg) / "signin" / (session + ".json")


def _read(path):
    return signin._read_session(path) or {}


def _write(path, data):
    from .appbridge import _atomic_write

    data["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    _atomic_write(path, json.dumps(data, ensure_ascii=False) + "\n")


def _response(code, error):
    return {"ok": False, "code": code, "error": error}


def _settings(cfg):
    return _root(cfg) / "run.json"


def _paused(cfg, run):
    return (_root(cfg) / (run + ".stop")).exists()


def _worker_alive(doc):
    pid = doc.get("pid")
    if type(pid) is not int or not browser._pid_alive(pid):
        return False
    expected = doc.get("process_start")
    actual = browser._process_start(pid) if expected is not None else None
    return actual is None or actual == expected


def _run_status(cfg):
    run = _read(_settings(cfg))
    if run.get("status") == "running" and not _worker_alive(run):
        run = {**run, "status": "paused", "detail": "Continue setup when you’re ready."}
    if run.get("id") and _paused(cfg, run["id"]) and run.get("status") == "running":
        run = {**run, "status": "stopping"}
    return {k: v for k, v in run.items() if k not in {"pid", "process_start"}}


def _attempt_status(path):
    doc = _read(path)
    if doc.get("status") in LIVE and not _worker_alive(doc):
        doc.update(status="stopped", detail="Start a new attempt when you’re ready.")
    return {k: v for k, v in doc.items() if k not in {"pid", "process_start"}}


def _norm_target(target):
    if not isinstance(target, str):
        return None
    if target in signin.PLATFORMS:
        return target
    return markets.canonical(target)


def _norm_run_markets(run):
    if not isinstance(run, dict):
        return run
    out = dict(run)
    if isinstance(out.get("markets"), list):
        out["markets"] = list(dict.fromkeys(c for m in out["markets"] if (c := markets.canonical(m))))
    if isinstance(out.get("links"), dict):
        links = {}
        for tag, row in out["links"].items():
            if isinstance(row, dict):
                canon = markets.canonical(row.get("market"))
                if canon:
                    acct_id = row.get("account") or str(tag).partition(":")[2]
                    new_row = dict(row, market=canon)
                    links[f"{canon}:{acct_id}"] = new_row
                    continue
            links[tag] = row
        out["links"] = links
    return out


def status(cfg):
    attempts = {}
    for path in (_root(cfg) / "signin").glob("*.json"):
        attempt = _attempt_status(path)
        norm = _norm_target(attempt.get("target"))
        if norm is None:
            continue
        attempt["target"] = norm
        key = (norm, attempt.get("existing"))
        if attempt.get("updated_at", "") >= attempts.get(key, {}).get("updated_at", ""):
            attempts[key] = attempt
    run = _run_status(cfg)
    return {"ok": True, "run": _norm_run_markets(run) if run else None, "attempts": list(attempts.values())}


def control(cfg, session, action):
    if not isinstance(session, str) or not SESSION.fullmatch(session) or action not in {"open", "stop"}:
        return _response("bad_input", "Choose a valid sign-in session.")
    path = _attempt(cfg, session)
    doc = _attempt_status(path)
    if doc.get("status") not in LIVE:
        return _response("finished", "This sign-in attempt has ended.")
    path.with_suffix("." + action).touch()
    return {"ok": True}


def stop(cfg):
    run = _read(_settings(cfg))
    if run.get("id"):
        (_root(cfg) / (run["id"] + ".stop")).touch()
    for attempt in status(cfg)["attempts"]:
        if attempt["status"] in LIVE:
            control(cfg, attempt["session"], "stop")
    return {"ok": True}


def _message():
    line = sys.stdin.buffer.raw.readline(INPUT_LIMIT + 1)
    if not line or len(line) > INPUT_LIMIT:
        return None
    msg = json.loads(line)
    return msg if isinstance(msg, dict) else None


class _Input:
    def __init__(self):
        self.code = queue.Queue(maxsize=1)
        self.waiting = threading.Event()
        self.closed = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while (msg := _message()) is not None:
                value = msg.pop("code", None)
                if isinstance(value, str) and self.waiting.is_set() and re.fullmatch(r"[0-9]{4,10}", value):
                    self.waiting.clear()
                    self.code.put_nowait(value)
                del value, msg
        except (ValueError, OSError, queue.Full):
            pass
        finally:
            self.closed.set()


def _code_prompt(copy):
    masked = re.search(r"[•*]{2,}(?:[0-9]{2,4}\b|@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}\b)", copy)
    length = re.search(r"\b([4-9]|10)[ -]digit\b", copy, re.I)
    desc = f"Enter the {length[1]} digit code" if length else "Enter the one-time code"
    return (f"{desc} sent to {masked[0]}." if masked else f"{desc}.")


def _signin_in_page(cfg, target, ctx, page, entry, credentials, expected, incoming, save, path, manual):
    platform = target in signin.PLATFORMS
    login = credentials.pop("login", "")
    password = credentials.pop("password", "")
    username_sent = password_sent = code_sent = False
    open_signal = path.with_suffix(".open")
    end = time.monotonic() + DEADLINE_S
    waiting = ""
    previous = None
    signed_out_form = False
    opened_market_login = False
    login_paths = set()
    while time.monotonic() < end:
        if incoming.closed.is_set() or path.with_suffix(".stop").exists():
            return "stopped", "Sign-in stopped.", None
        if page.is_closed():
            return "stopped", "The tab closed.", None
        if open_signal.exists() and not manual:
            manual = True
            login = password = ""
            incoming.waiting.clear()
            web.reveal(ctx, page, entry)
            save("tab_open", "Finish signing in in the tab.")
        try:
            allowed = web.safe_origin(page.url, web.SOCIAL_HOSTS[target], entry) if platform else markets.safe(target, page.url)
            if not allowed:
                raise web.Manual("Open the tab to finish signing in.")
            copy = web.visible_text(page)
            if platform:
                outcome, seen = signin.inspect_signin_page(target, ctx, page)
                if outcome == "pick_channel":
                    channels = [row for row in seen["channels"] if web.identity_matches(row, expected)]
                    if len(channels) == 1:
                        return "connected", "Done.", channels[0]
                    if manual:
                        if waiting != "channel":
                            save("tab_open", "Choose your YouTube channel in the tab.")
                            waiting = "channel"
                    else:
                        raise web.Manual("Choose your YouTube channel in the tab.")
                if outcome == "signed_in":
                    if (not expected and manual) or web.identity_matches(seen, expected):
                        return "connected", "Done.", seen
                    return "failed", "The signed-in handle is different. Check the account and try again.", None
            else:
                seen = markets.market_identity(page)
                if seen and (not login or seen.casefold() == login.casefold()):
                    return "connected", "Done.", {}
                if seen:
                    raise web.Manual("Check which account is signed in on the marketplace.")
                check = markets.market_signin_state(target, page)
                if (manual or signed_out_form) and check == connections._P_CONNECTED and not seen:
                    return "connected", "Done.", {}
                if not manual and not waiting and not opened_market_login and not signed_out_form:
                    if web.unique_visible(page.locator(web.USER)) is None:
                        opened_market_login = web.click_named(page, r"^(?:Log in|Sign in|Continue with email)$")
                        if opened_market_login:
                            continue
            if manual or waiting == "needs_you":
                page.wait_for_timeout(550)
                continue
            if password_sent and web.WRONG.search(copy):
                return "failed", "The site refused the password. Check it and try again.", None
            if web.REFUSED.search(copy):
                raise web.Manual("The site needs you to sign in directly. Open the tab to continue.")
            code = web.unique_visible(page.locator(web.CODE))
            hard_check = bool(page.locator('iframe[src*="captcha"], [data-captcha], [data-passkey], [data-security-check]').count())
            if hard_check or (code is None and web.security_step(page, target, copy)):
                raise web.Manual("Finish the security check in the tab.")
            if code is None and target == "tiktok" and not username_sent and not password_sent:
                for label in (r"^Use phone\s*/\s*email\s*/\s*username$", r"^Log in with email or username$"):
                    if label not in login_paths and web.click_named(page, label):
                        login_paths.add(label)
                        break
            if code is not None:
                if code_sent and time.monotonic() - previous > 3:
                    raise web.Manual("The site needs another check. Open the tab to continue.")
                if not code_sent and waiting != "code_needed":
                    incoming.waiting.set()
                    save("code_needed", _code_prompt(copy))
                    waiting = "code_needed"
                    login = password = ""
                if not code_sent:
                    try:
                        value = incoming.code.get_nowait()
                    except queue.Empty:
                        page.wait_for_timeout(300)
                        continue
                    code_sent = True
                    previous = time.monotonic()
                    web.check_form(code, page.url)
                    code.fill(value, timeout=web.ACTION_MS)
                    del value
                    web.submit(page, code)
                    save("signing_in", "Signing in")
            elif waiting == "code_needed":
                incoming.waiting.clear()
                waiting = ""
            field = web.unique_visible(page.locator(web.PASSWORD))
            user = web.unique_visible(page.locator(web.USER))
            if field is not None and not password_sent and password:
                web.check_form(field, page.url)
                if user is not None and not username_sent:
                    user.fill(login, timeout=web.ACTION_MS)
                password_sent = signed_out_form = True
                previous = time.monotonic()
                field.fill(password, timeout=web.ACTION_MS)
                password = ""
                web.submit(page, field)
            elif user is not None and not username_sent and not password_sent:
                username_sent = signed_out_form = True
                previous = time.monotonic()
                web.check_form(user, page.url)
                user.fill(login, timeout=web.ACTION_MS)
                web.submit(page, user)
            elif field is not None and password_sent and time.monotonic() - previous > 6:
                raise web.Manual("The site needs you to sign in directly. Open the tab to continue.")
            elif not waiting and time.monotonic() - (previous or (end - DEADLINE_S)) > 12:
                raise web.Manual("Open the tab to finish signing in.")
            page.wait_for_timeout(350)
        except web.Manual as need:
            if waiting != "needs_you" and not manual:
                incoming.waiting.clear()
                login = password = ""
                waiting = "needs_you"
                save("needs_you", str(need))
                try:
                    web.reveal(ctx, page, entry, focus=False)
                except Exception:
                    pass
            page.wait_for_timeout(500)
        except Exception:
            # Playwright errors can contain input values. Return fixed messages only.
            if page.is_closed():
                return "stopped", "The tab closed.", None
            if waiting != "needs_you" and not manual:
                incoming.waiting.clear()
                login = password = ""
                waiting = "needs_you"
                save("needs_you", "Open the tab to finish signing in.")
                try:
                    web.reveal(ctx, page, entry, focus=False)
                except Exception:
                    pass
            time.sleep(0.3)
    return "failed", "Sign-in timed out.", None


def _existing(cfg, target, existing):
    acct = cfg.account(existing) if existing else None
    if existing and (acct is None or acct.platform != target):
        raise ValueError("invalid account selection")
    return acct


def signin_worker(cfg, args):
    if connections.canonical_marketplace(args.get("target")) in connections.BOT_BROWSER_FORBIDDEN:
        return _response("bot_browser_forbidden", "CLIPPING terms (section 4) forbid automated browsers. Open clipping.net in your normal browser and confirm connection yourself.")
    target = _norm_target(args.get("target"))
    session = args.get("session")
    if target is None or not isinstance(session, str) or not SESSION.fullmatch(session):
        return _response("bad_input", "Choose an account to connect.")
    path = _attempt(cfg, session)
    existing = args.get("accountId")
    acct = _existing(cfg, target, existing)
    platform = target in signin.PLATFORMS
    manual = args.get("manual") is True
    if not platform and (not manual or args.get("login") is not None or args.get("password") is not None):
        return _response("bad_input", "Sign in to marketplaces in the browser window; never send a password.")
    expected = acct.handle if acct else args.get("handle") or ""
    if platform and not acct and not manual and (not isinstance(expected, str) or not HANDLE.fullmatch(expected)):
        return _response("handle_needed", "Enter the public handle you want to connect.")
    pair = ("social-" + (acct.id if acct else target)) if platform else ("market-" + target)
    pair = re.sub(r"[^\w.-]", "_", pair)
    doc = {"session": session, "target": target, "existing": existing, "pid": os.getpid(), "process_start": browser._process_start(os.getpid())}

    def save(state, detail, **extra):
        doc.update(status=state, detail=detail, **extra)
        _write(path, doc)

    with browser.file_lock(_root(cfg) / (pair + ".lock"), wait_seconds=0):
        save("signing_in", "Signing in")
        print(json.dumps({"ok": True}), flush=True)
        incoming = _Input()
        profile = signin._staging_profile_dir(cfg.home, session) if platform else markets.profile(cfg, target)
        entry = signin.login_url(target) if platform else markets.entry_for(target)
        if platform and not web.safe_origin(entry, web.SOCIAL_HOSTS[target], entry):
            save("failed", "The sign-in address is invalid.")
            return None
        lock = browser.browser_locks(cfg.home, acct.id, wait_seconds=0) if acct else nullcontext()
        existing_lock = browser.profile_lock(cfg.home, acct.profile_dir, timeout_s=0) if acct else nullcontext()
        try:
            with lock, existing_lock:
                with web.open_profile(cfg, profile, entry, manual=manual, proxy=acct.proxy if acct else None) as (ctx, page):
                    try:
                        web.go(page, entry)
                    except Exception as e:
                        if type(e).__name__ != "TimeoutError":
                            raise
                        web.go(page, entry)  # nothing was typed yet, so opening the page again is safe
                    if manual:
                        save("tab_open", "Finish signing in in the tab.")
                    state, text, seen = _signin_in_page(cfg, target, ctx, page, entry, args, expected, incoming, save, path, manual)
                    if state == "connected":
                        page.wait_for_timeout(750)
                    if acct and state == "connected":
                        stable = acct.channel_id if target == "youtube" else acct.platform_user_id
                        if not web.identity_matches(seen, acct.handle, stable):
                            state, text = "failed", "This browser signed in to a different account."
                if state == "connected" and (incoming.closed.is_set() or path.with_suffix(".stop").exists()):
                    state, text = "stopped", "Sign-in stopped."
                if platform and state == "connected":
                    # For a new card, refuse an existing row instead of replacing its live profile.
                    from . import appbridge
                    with browser.file_lock(cfg.home / "locks" / "signin-finalize.lock", wait_seconds=5):
                        seen_id = seen.get("platform_user_id") or seen.get("channel_id")
                        seen_handle = signin._norm_handle(seen["handle"])
                        known = any(a.platform == target and (
                            signin._norm_handle(a.handle) == seen_handle
                            or (seen_id and seen_id in (a.channel_id, a.platform_user_id))
                        ) for a in load(cfg.home).accounts if not acct or a.id != acct.id)
                        if known:
                            state, text = "failed", "That account is already listed. Use its card to sign in again."
                        else:
                            if acct:
                                current = load(cfg.home).account(acct.id)
                                if current is None or current.profile_dir != acct.profile_dir or current.handle != acct.handle:
                                    save("failed", "The account changed while you were signing in.")
                                    return None
                            state, payload = signin._save_signed_in_account(
                                cfg, target, seen["handle"], profile, seen.get("channel_id"),
                                seen.get("instagram_user_id"), seen.get("platform_user_id"), existing, None,
                            )
                            if state == "connected":
                                a = payload["account"]
                                if args.get("newAccount") is True and not (acct and acct.raw.get("created_at")):
                                    appbridge.yaml_update_account(cfg.accounts_file, a["id"], {
                                        "created_at": datetime.now().date().isoformat(),
                                    })
                                if acct:
                                    appbridge.yaml_update_account(cfg.accounts_file, acct.id, {
                                        "profile_dir": signin._rel_profile_dir(cfg.home, profile),
                                    })
                                save("connected", "Done.", account={"id": a["id"], "handle": a["handle"], "platform": a["platform"]})
                                return None
                            state, text = "failed", "The account could not be saved."
                if not platform and state == "connected" and target in connections.MARKETPLACES:
                    from . import appbridge
                    now = iso()
                    with appbridge._rw_db(cfg) as conn:
                        connections._save(conn, connections.Connection(target, str(profile), "connected", "ok", now, now))
                save(state, text)
        except (browser.ProfileBusy, browser.LockBusy):
            save("failed", "The browser profile is busy. Try again when posting has finished.")
        except browser.BrowserMissingError:
            save("failed", "Install Chrome or Edge, then try again.")
        except Exception as e:
            _note_failure(cfg, target, e)
            save("failed", "The sign-in page took too long to open. Try again." if type(e).__name__ == "TimeoutError"
                 else "Could not complete sign-in. Use the browser tab to try again.")
        finally:
            args.clear()
            if platform:
                fresh = load(cfg.home)
                if not any(a.profile_dir.resolve() == profile.resolve() for a in fresh.accounts):
                    signin._cleanup_staging(profile)
    return None


def _spawn_run(cfg, run):
    from .appbridge import _detached_popen_kwargs

    root = _root(cfg)
    signal = root / (run["id"] + ".stop")
    signal.unlink(missing_ok=True)
    run.update(status="running", detail="Linking accounts", pid=os.getpid(), process_start=browser._process_start(os.getpid()))
    _write(_settings(cfg), run)
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "autoclip.connect_setup", "run", run["id"]],
            env={**os.environ, "AUTOCLIP_HOME": str(cfg.home)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **_detached_popen_kwargs(),
        )
    except OSError:
        run.update(status="paused", detail="Could not start setup. Try again.", pid=None)
        _write(_settings(cfg), run)
        return _response("start_failed", run["detail"])
    run.update(pid=child.pid, process_start=browser._process_start(child.pid))
    _write(_settings(cfg), run)
    return {"ok": True, "run": _run_status(cfg)}


def start(cfg, approved=None):
    root = _root(cfg)
    with browser.file_lock(root / "run.lock", wait_seconds=0):
        existing = _read(_settings(cfg))
        if existing.get("status") == "running" and _worker_alive(existing):
            if approved is not None:
                return _response("busy", "Finish or stop the current setup first.")
            return {"ok": True, "run": _run_status(cfg)}
        if approved is not None:
            attempts = approved.get("attempts")
            raw_chosen = approved.get("markets")
            if isinstance(raw_chosen, list) and any(
                isinstance(m, str) and connections.canonical_marketplace(m) in connections.BOT_BROWSER_FORBIDDEN
                for m in raw_chosen
            ):
                return _response("bot_browser_forbidden", "CLIPPING terms (section 4) forbid automated browsers. Open clipping.net in your normal browser and confirm connection yourself.")
            if (not isinstance(attempts, list) or any(not isinstance(s, str) or not SESSION.fullmatch(s) for s in attempts)
                    or not isinstance(raw_chosen, list)
                    or any(not isinstance(m, str) or markets.canonical(m) is None for m in raw_chosen)):
                return _response("bad_input", "Choose accounts and marketplaces to connect.")
            chosen = list(dict.fromkeys(markets.canonical(m) for m in raw_chosen))
            existing = _norm_run_markets(existing)
            run = {
                "id": str(uuid.uuid4()), "approved": True, "markets": chosen,
                "accounts": [a.id for a in cfg.accounts if a.active and a.platform in signin.PLATFORMS],
                "attempts": list(dict.fromkeys(attempts)), "links": {},
            }
            # Retain unfinished cleanup and successful pairs inside a resumed run.
            same_selection = set(existing.get("markets", [])) == set(chosen)
            restore_pending = existing.get("id") and any((root / existing["id"]).glob("*/restore.json"))
            if restore_pending and not same_selection:
                return _response("restore_pending", "Continue setup to restore the original profile text first.")
            if same_selection and existing.get("approved") and existing.get("status") != "done":
                run["id"] = existing["id"]
                run["links"] = existing["links"]
            return _spawn_run(cfg, run)
        if existing.get("approved") and existing.get("status") in {"paused", "needs_you", "running"}:
            return _spawn_run(cfg, existing)
        if existing.get("approved") and existing.get("status") == "done":
            return {"ok": True, "run": _run_status(cfg)}
        run = {"id": str(uuid.uuid4()), "status": "awaiting_approval", "detail": "Press Connect everything in PublikClip to approve setup.", "links": {}}
        _write(_settings(cfg), run)
        return {"ok": True, "run": run}


def _pair_work(cfg, run_id, key, account_id):
    pair = uuid.uuid5(uuid.NAMESPACE_URL, f"{key}:{account_id}").hex
    return _root(cfg) / run_id / pair


def _run_pair(cfg, run, key, acct, cancelled, *, restore_only=False):
    path = _settings(cfg)
    tag = f"{key}:{acct.id}"
    row = run["links"].get(tag) or {"market": key, "account": acct.id, "handle": acct.handle, "platform": acct.platform}
    if row.get("status") == "connected" and signin._norm_handle(row["handle"]) == signin._norm_handle(acct.handle):
        return
    row.update(handle=acct.handle, platform=acct.platform)
    row.pop("action", None)
    name = markets.MARKETS[key].name
    row.update(status="linking", detail=f"Linking @{acct.handle} on {name}")
    run["links"][tag] = row
    _write(path, run)
    work = _pair_work(cfg, run["id"], key, acct.id)
    try:
        ok = markets.run_pair(cfg, key, acct, work, cancelled, restore_only=restore_only)
        row.update(status="connected" if ok else "pending", detail="Done." if ok else "Continue to check the connection.")
    except markets.RestoreRequired as need:
        row.update(status="needs_you", detail=str(need), action="edit_profile")
    except markets.ProviderSigninRequired as need:
        row.update(status="needs_you", detail=str(need), action="provider_signin")
    except markets.MarketSigninRequired as need:
        row.update(status="needs_you", detail=str(need), action="market_signin")
    except markets.SigninRequired as need:
        row.update(status="needs_you", detail=str(need), action="signin")
    except web.Manual as need:
        row.update(status="needs_you", detail=str(need), action="link")
    except (browser.ProfileBusy, browser.LockBusy):
        row.update(status="needs_you", detail="The profile is busy. Continue when posting has finished.", action="retry")
    except Exception:
        row.update(status="needs_you", detail=f"Open {name} to check the connection.", action="link")
    if (work / "restore.json").exists() and row.get("action") not in {"edit_profile", "signin"}:
        row.update(status="needs_you", detail="Continue setup to restore the original profile text.", action="restore")
    _write(path, run)


def _run(cfg, run_id):
    path = _settings(cfg)
    with browser.file_lock(_root(cfg) / "run.lock", wait_seconds=5):
        run = _read(path)
    if run.get("id") != run_id or run.get("approved") is not True:
        return
    cancelled = lambda: _paused(cfg, run_id)
    deadline = time.monotonic() + DEADLINE_S
    processed = set()
    latest = []
    allowed_accounts = set()
    while not cancelled():
        latest = [_attempt_status(_attempt(cfg, s)) for s in run.get("attempts", [])]
        in_progress = any(not d or d.get("status") in LIVE for d in latest)
        account_ids = list(dict.fromkeys([
            *run["accounts"], *(d["account"]["id"] for d in latest if d.get("account"))
        ]))
        if account_ids != run["accounts"]:
            run["accounts"] = account_ids
            _write(path, run)
        fresh = load(cfg.home)
        busy_accounts = {d.get("existing") for d in latest if d.get("status") in LIVE}
        busy_markets = {d.get("target") for d in latest if d.get("status") in LIVE}
        allowed_accounts = {a.id for a in fresh.accounts if a.active and a.id in account_ids}
        for acct in fresh.accounts:
            if acct.id in busy_accounts or cancelled():
                continue
            for key in run["markets"]:
                pair = key, acct.id
                if cancelled() or pair in processed or key in busy_markets or acct.platform not in markets.MARKETS[key].platforms:
                    continue
                restore_only = acct.id not in allowed_accounts
                if restore_only and not (_pair_work(cfg, run_id, key, acct.id) / "restore.json").exists():
                    continue
                _run_pair(fresh, run, key, acct, cancelled, restore_only=restore_only)
                processed.add(pair)
        if not in_progress or time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    run["links"] = {
        tag: row for tag, row in run["links"].items()
        if row["account"] in allowed_accounts
        or (_pair_work(cfg, run_id, row["market"], row["account"]) / "restore.json").exists()
    } if not cancelled() else run["links"]
    if cancelled():
        final = "paused", "Setup stopped."
    elif not allowed_accounts:
        final = "needs_you", "Sign in to a posting account to continue."
    elif any(d.get("status") != "connected" for d in latest) or any(r["status"] != "connected" for r in run["links"].values()):
        final = "needs_you", "Finish the remaining connections."
    else:
        final = "done", "All connected."
    run.update(status=final[0], detail=final[1], pid=None)
    _write(path, run)


def follow_up(cfg, args):
    if connections.canonical_marketplace(args.get("target")) in connections.BOT_BROWSER_FORBIDDEN:
        return _response("bot_browser_forbidden", "CLIPPING terms (section 4) forbid automated browsers. Open clipping.net in your normal browser and confirm connection yourself.")
    key, session, account_id = markets.canonical(args.get("target")), args.get("session"), args.get("accountId")
    if key is None or not isinstance(session, str) or not SESSION.fullmatch(session):
        return _response("bad_input", "Choose a marketplace connection.")
    acct = cfg.account(account_id) if isinstance(account_id, str) else None
    run = _norm_run_markets(_read(_settings(cfg)))
    if acct is None or f"{key}:{acct.id}" not in run.get("links", {}):
        return _response("not_found", "Run setup to check this connection first.")
    path = _attempt(cfg, session)
    row = run["links"][f"{key}:{acct.id}"]
    edit = row.get("action") == "edit_profile"
    entry = signin.login_url(acct.platform) if edit else markets.entry_for(key)
    profile = acct.profile_dir if edit else markets.profile(cfg, key)
    doc = {"session": session, "target": key, "existing": acct.id, "pid": os.getpid(), "process_start": browser._process_start(os.getpid()), "kind": "link"}

    def save(state, detail):
        doc.update(status=state, detail=detail)
        _write(path, doc)

    if row.get("action") == "provider_signin":
        save("tab_open", f"Finish signing in as @{acct.handle} on the access page.")
        print(json.dumps({"ok": True}), flush=True)
        incoming = _Input()
        cancelled = lambda: incoming.closed.is_set() or path.with_suffix(".stop").exists()
        try:
            work = _pair_work(cfg, run["id"], key, acct.id)
            if markets.run_pair(cfg, key, acct, work, cancelled, handoff=True):
                save("connected", "Done. Continue setup to check the rest.")
            else:
                save("stopped", "The access tab closed.")
        except web.Manual as need:
            save("failed", str(need))
        except Exception:
            save("failed", "Could not complete the access step.")
        return None

    lock = browser.browser_locks(cfg.home, acct.id, wait_seconds=0) if edit else browser.file_lock(
        _root(cfg) / f"market-{key}.lock", wait_seconds=0
    )
    with lock:
        name = markets.MARKETS[key].name
        choose = f"Choose @{acct.handle} in the {name} tab."
        save("tab_open", "Remove the verification code in the profile editor." if edit else choose)
        print(json.dumps({"ok": True}), flush=True)
        incoming = _Input()
        try:
            with web.open_profile(cfg, profile, entry, manual=True, proxy=acct.proxy if edit else None) as (_, page):
                if edit:
                    web.go(page, markets._editor(acct, entry))
                else:
                    web.go(page, entry)
                    markets.account_page(key, page)
                until = time.monotonic() + DEADLINE_S
                while (not incoming.closed.is_set() and not path.with_suffix(".stop").exists()
                        and not page.is_closed() and time.monotonic() < until):
                    if not edit:
                        login = markets.market_signin_state(key, page) == connections._P_LOGIN
                        text = f"Log in to {name} in the tab, then add @{acct.handle}." if login else choose
                        if text != doc["detail"]:
                            save("tab_open", text)
                    if not edit and markets._proof(key, page, acct):
                        markets._reload_accounts(key, page)
                        if markets._proof(key, page, acct):
                            save("connected", "Done. Continue setup to check the rest.")
                            return None
                    page.wait_for_timeout(500)
            save("stopped", "The tab closed.")
        except browser.BrowserMissingError:
            save("failed", "Install Chrome or Edge, then try again.")
        except (browser.ProfileBusy, browser.LockBusy):
            save("failed", "That tab is already open.")
        except Exception as e:
            _note_failure(cfg, key, e)
            save("failed", "Could not open the marketplace tab.")
    return None


def _disable_diagnostics():
    for name in ("DEBUG", "PWDEBUG", "NODE_DEBUG", "PYTHONFAULTHANDLER", "CHROME_LOG_FILE"):
        os.environ.pop(name, None)
    if os.name != "nt":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.umask(0o077)


def _contain_on_windows():
    if os.name == "nt":
        from . import winprocess
        winprocess.contain_current_process()


def main():
    _disable_diagnostics()
    cfg = load()
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        run = sys.argv[2]
        if SESSION.fullmatch(run):
            _contain_on_windows()
            _run(cfg, run)
        return
    # This entry point is called only by the desktop's dedicated stdin transport.
    # The ordinary app bridge parser has no route that reads stdin.
    args = None
    try:
        args = _message() or {}
        kind = args.get("kind")
        if kind == "sign_in":
            _contain_on_windows()
            result = signin_worker(cfg, args)
        elif kind == "follow_up":
            _contain_on_windows()
            result = follow_up(cfg, args)
        elif kind == "approve":
            result = start(cfg, args)
        else:
            result = _response("bad_input", "Choose an account setup action.")
    except browser.LockBusy:
        result = _response("busy", "Account setup is already running.")
    except Exception:
        result = _response("connect_failed", "Could not start account setup.")
    finally:
        if args is not None:
            args.clear()
    if result is not None:
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
