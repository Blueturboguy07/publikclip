"""Browser operations for account setup. Only documented, visible page controls are used."""
from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import urlsplit

from . import connections, signin
from .post import browser

SOCIAL_HOSTS = {
    "youtube": {"studio.youtube.com", "www.youtube.com", "accounts.google.com"},
    "instagram": {"www.instagram.com", "instagram.com"},
    "tiktok": {"www.tiktok.com", "tiktok.com"},
}
USER = 'input[autocomplete="username"], input[name="username"], input[name="email"], input[type="email"], input[name="identifier"]'
PASSWORD = 'input[type="password"]'
CODE = ('input[autocomplete="one-time-code"], input[name="verificationCode"], '
        'input[name="security_code"], input[name="verification_code"], input[name="totpPin"]')
WRONG = re.compile(r"incorrect password|wrong password|password (?:was |is )?incorrect|invalid (?:password|credentials)|username or password|password you entered", re.I)
REFUSED = re.compile(r"browser or app may not be secure|couldn.t sign you in|automated (?:sign.in|login)|sign.in (?:is )?blocked|too many attempts", re.I)
CHECK = re.compile(
    r"captcha|use your (?:passkey|security key)|security (?:check|verification)|is this you|"
    r"verify (?:it.s|that it.s) you|approve (?:this |the )?(?:login|sign.in)|check your device|"
    r"unusual (?:traffic|activity)|suspicious (?:login|activity)|confirm you.re human",
    re.I,
)
SUBMIT = r"(?:log\s?in|sign\s?in|next|continue|submit|verify|confirm|send (?:a )?code|email me a code)"
ACTION_MS = 2500


def safe_origin(url: str, hosts: set[str], entry: str) -> bool:
    target, original = urlsplit(url), urlsplit(entry)
    if original.hostname in {"127.0.0.1", "localhost", "::1"}:
        return (target.scheme, target.netloc) == (original.scheme, original.netloc)
    return target.scheme == "https" and target.netloc in hosts


def local_entry(url: str) -> bool:
    return urlsplit(url).hostname in {"127.0.0.1", "localhost", "::1"}


def unique_visible(locator):
    choices = locator.filter(visible=True)
    return choices.first if choices.count() == 1 else None


def click_named(page, names: str) -> bool:
    for role in ("button", "link", "tab", "menuitem"):
        button = unique_visible(page.get_by_role(role, name=re.compile(names, re.I)))
        if button is not None and button.is_enabled():
            button.click(timeout=ACTION_MS)
            return True
    return False


def check_form(field, page_url) -> None:
    form = field.locator("xpath=ancestor::form[1]")
    if not form.count():
        return
    if local_entry(page_url) and form.get_attribute("data-js-signin") is not None:
        return
    if not form.evaluate("""f => f.method.toLowerCase() === 'post'
        && new URL(f.action).origin === location.origin
        && !f.querySelector('[formaction], [formmethod]')"""):
        raise Manual("Finish signing in on the site.")


def submit(page, field) -> None:
    form = field.locator("xpath=ancestor::form[1]")
    if form.count():
        button = unique_visible(form.locator('button[type="submit"], input[type="submit"]'))
        if button is not None and button.is_enabled():
            button.click(timeout=ACTION_MS)
            return
    if not click_named(page, rf"^{SUBMIT}$"):
        raise Manual("Finish signing in on the site.")


class Manual(Exception):
    """A fixed message explaining the next human step."""


def visible_text(page) -> str:
    return page.locator("body").inner_text(timeout=1000)[:12000]


def security_step(page, platform: str, text: str) -> bool:
    if CHECK.search(text) or page.locator('iframe[src*="captcha"], [data-captcha], [data-passkey], [data-security-check]').count():
        return True
    url = urlsplit(page.url)
    standard_google_password = (
        url.netloc == "accounts.google.com" and url.path.endswith("/challenge/pwd")
        and unique_visible(page.locator('input[type="password"][name="Passwd"]')) is not None
    )
    if standard_google_password:
        return False
    block = browser.detect_block(page, platform)
    return bool(block and block.kind != "login_required") or bool(
        re.search(r"/(?:checkpoint|challenge|captcha|passkey)(?:/|$)", url.path, re.I)
    )


def verified_identity(platform, ctx, page, entry):
    if not safe_origin(page.url, SOCIAL_HOSTS[platform], entry):
        return None
    # Sign-in's posting identity readers also understand the loopback fixture markers.
    outcome, data = signin.inspect_signin_page(platform, ctx, page)
    if outcome == "signed_in":
        return data
    return None


def identity_matches(seen, expected, stable=None) -> bool:
    if not seen or signin._norm_handle(seen.get("handle")) != signin._norm_handle(expected):
        return False
    return not stable or (seen.get("platform_user_id") or seen.get("channel_id")) == stable


def _disable_saved_passwords(profile: Path) -> None:
    prefs = profile / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True, exist_ok=True)
    try:
        settings = json.loads(prefs.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    settings["credentials_enable_service"] = False
    settings.setdefault("profile", {}).update({
        "password_manager_enabled": False, "password_manager_leak_detection": False,
    })
    settings.setdefault("autofill", {})["profile_enabled"] = False
    tmp = prefs.with_name("Preferences.connect-tmp")
    tmp.write_text(json.dumps(settings), encoding="utf-8")
    os.replace(tmp, prefs)


def _forget_open_tabs(profile: Path) -> None:
    """CN1: the browser's list of open tabs keeps typed form text, so a sign-in code would stay on disk. The login
    itself lives in the cookies and is not touched."""
    shutil.rmtree(profile / "Default" / "Sessions", ignore_errors=True)


@contextmanager
def open_profile(cfg, path: Path, entry: str, *, manual=False, proxy=None, driver=None):
    """Use stock Playwright with the existing posting lock and browser session."""
    from playwright.sync_api import sync_playwright

    spec = browser.resolve_browser()
    if spec is None:
        raise browser.BrowserMissingError("Install a browser to connect accounts.")
    headless = local_entry(entry)
    with browser.profile_lock(cfg.home, path, timeout_s=0):
        _disable_saved_passwords(path)
        _forget_open_tabs(path)
        with (nullcontext(driver) if driver is not None else sync_playwright()) as pw:
            args = ["--disable-breakpad", "--disable-crash-reporter", "--disable-session-crashed-bubble"]
            if not manual and not headless:
                args += ["--start-minimized", "--window-position=-32000,-32000"]
            kwargs = {
                "user_data_dir": str(path), "headless": headless, "no_viewport": True,
                "args": args, "chromium_sandbox": not headless, "service_workers": "block",
            }
            if spec.channel:
                kwargs["channel"] = spec.channel
            kwargs.update(browser.own_start(spec))
            if proxy:
                kwargs["proxy"] = {"server": proxy}
            ctx = pw.chromium.launch_persistent_context(**kwargs)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(ACTION_MS)
                if not manual and not headless:
                    _window(ctx, page, {"windowState": "minimized"})
                yield ctx, page
            finally:
                try:
                    ctx.close()
                finally:
                    _forget_open_tabs(path)


def _window(ctx, page, bounds):
    session = ctx.new_cdp_session(page)
    try:
        window_id = session.send("Browser.getWindowForTarget")["windowId"]
        session.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds})
    finally:
        session.detach()


def reveal(ctx, page, entry, *, focus=True):
    if local_entry(entry):
        return
    _window(ctx, page, {"windowState": "normal"})
    _window(ctx, page, {"left": 80, "top": 80, "width": 1100, "height": 800})
    if focus:
        page.bring_to_front()


def go(page, url):
    connections._goto(page, url)


@contextmanager
def public_page(driver):
    """Read the profile without any saved session or cookies."""
    spec = browser.resolve_browser()
    if spec is None:
        raise browser.BrowserMissingError("Install a browser to connect accounts.")
    options = {**({"channel": spec.channel} if spec.channel else {}), **browser.own_start(spec)}
    instance = driver.chromium.launch(headless=True, **options)
    try:
        yield instance.new_page()
    finally:
        instance.close()
