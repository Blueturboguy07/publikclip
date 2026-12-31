"""Per-marketplace setup configuration and ordinary OAuth / bio verification."""
from __future__ import annotations

import html
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from . import connect_browser as web, connections, signin
from .types import canonical_marketplace
from .post import browser


@dataclass(frozen=True)
class Market:
    name: str
    entry: str
    hosts: frozenset[str]
    method: str
    platforms: tuple[str, ...]
    proof: str
    listed_is_linked: bool = False
    code_ttl: int = 0


PLATFORMS = signin.PLATFORMS
MARKETS = {
    "clipster": Market("Clipster", "https://www.clipster.com/discover", frozenset({"www.clipster.com", "app.clipster.com", "client.clipster.com", "clipster.com"}), "oauth", PLATFORMS, "Connected|Linked"),
    "vyro": Market("Vyro", "https://app.vyro.com/", frozenset({"app.vyro.com", "api.vyro.com", "vyro.com"}), "oauth", PLATFORMS, "Connected|Active|Linked", listed_is_linked=True),
    "tryshoot": Market("Try Shoot", "https://tryshoot.com/settings?tab=connected", frozenset({"tryshoot.com", "www.tryshoot.com"}), "oauth", PLATFORMS, "Connected|Linked"),
    "promotefun": Market("Promote.fun", "https://www.promote.fun/", frozenset({"www.promote.fun", "promote.fun"}), "bio", ("youtube", "instagram"), "Verified|Connected|Linked", code_ttl=600),
    "contentrewards": Market("Content Rewards", connections.ACCOUNT_URLS["contentrewards"], frozenset({"contentrewards.com", "www.contentrewards.com"}), "manual", PLATFORMS, "Connected|Linked"),
}

_ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "promotefun": ("PROMOTEFUN", "PROMOTE"),
    "tryshoot": ("TRYSHOOT", "SHOOT"),
}


def canonical(key: str | None) -> str | None:
    """Normalize a marketplace ID or legacy alias to a key in MARKETS, or None."""
    canon = canonical_marketplace(key)
    return canon if canon in MARKETS else None
START = r"^(?:Connect|Link|Add)(?: an?)? (?:social |connected )?account$"
NAMES = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok"}
CLIENT = {"youtube": "accounts.google.com", "instagram": "www.instagram.com", "tiktok": "www.tiktok.com"}


def entry_for(key):
    key = canonical(key) or key
    for env_key in _ENV_ALIASES.get(key, (key.upper(),)):
        override = os.environ.get(f"AUTOCLIP_CONNECT_URL_{env_key}", "")
        if web.local_entry(override):
            return override
    return MARKETS[key].entry


def profile(cfg, key):
    key = canonical(key) or key
    if key in connections.MARKETPLACES or key == "promotefun":
        return connections.profile_dir_for(cfg, key)
    return cfg.profiles_dir / f"marketplace_{key}"


def hosts(key):
    key = canonical(key) or key
    return set(MARKETS[key].hosts)


def safe(key, url):
    key = canonical(key) or key
    return web.safe_origin(url, hosts(key), entry_for(key))


def market_identity(page):
    identity = web.unique_visible(page.locator('[data-account-email], [data-current-account]'))
    if identity is not None:
        return identity.get_attribute("data-account-email") or identity.get_attribute("data-current-account")
    return None


def market_signin_state(key, page):
    key = canonical(key) or key
    if not safe(key, page.url):
        return connections._P_NOMARKER
    if key in connections.MARKETPLACES:
        state = connections._probe(page, key)
        if state != connections._P_NOMARKER:
            return state
    signed_in = page.locator('[data-connected-accounts], [data-marketplace-account]').filter(visible=True)
    if signed_in.count() or web.unique_visible(page.get_by_role(
        "heading", name=re.compile(r"^(?:Connected Accounts|Social Accounts)$", re.I)
    )):
        return connections._P_CONNECTED
    if (web.unique_visible(page.locator(web.PASSWORD)) is not None
            or web.unique_visible(page.get_by_role("link", name=re.compile(r"^(?:Log in|Sign in)$", re.I)))):
        return connections._P_LOGIN
    return connections._P_NOMARKER


def account_page(key, page):
    """Navigate by accessible labels when a marketplace keeps settings inside its SPA."""
    key = canonical(key) or key
    if not safe(key, page.url):
        raise web.Manual("Open the marketplace and finish signing in.")
    for names in (
        r"^(?:Profile|Your profile|Open profile menu|Account menu)$",
        r"^(?:Settings|Account settings)$",
        r"^(?:Connected Accounts|Social accounts|Connections|My accounts)$",
    ):
        if web.unique_visible(page.get_by_text(re.compile(r"^Connected Accounts$", re.I))) and names.startswith("^(?:Profile"):
            continue
        if web.click_named(page, names):
            page.wait_for_timeout(350)
        if not safe(key, page.url):
            raise web.Manual("Open the marketplace and finish signing in.")


def _proof(key, page, acct) -> bool:
    if not safe(key, page.url):
        return False
    handle = signin._norm_handle(acct.handle)
    rows = page.locator('[data-connected-account], [data-linked-account], tr, [role="row"], li')
    for row in rows.filter(visible=True).all()[:100]:
        if row.locator('[data-connected-account], [data-linked-account], tr, [role="row"], li').count():
            continue
        platform = row.get_attribute("data-platform")
        marked_handle = row.get_attribute("data-handle")
        status = row.get_attribute("data-status") or row.inner_text(timeout=1000)
        if re.search(r"not\s+(?:connected|linked|verified)|reconnect|relink\s+(?:needed|required)|expired|disconnected|pending|inactive", status, re.I):
            continue
        if not re.search(rf"\b(?:{MARKETS[key].proof})\b", status, re.I) and not (
            MARKETS[key].listed_is_linked and (
                platform and marked_handle and row.locator("xpath=ancestor::*[@data-connected-accounts][1]").count()
                or row.get_attribute("data-connected-account") is not None
            )
        ):
            continue
        if not platform or not marked_handle:
            copy = row.inner_text(timeout=1000)
            if not re.search(rf"\b{NAMES[acct.platform]}\b", copy, re.I):
                continue
            if not re.search(rf"(?<![\w.@-])@?{re.escape(handle)}(?![\w.@-])", copy, re.I):
                continue
            platform, marked_handle = acct.platform, handle
        if platform.casefold() == acct.platform and signin._norm_handle(marked_handle) == handle:
            return True
    return False


def _start_link(key, page, acct):
    if not safe(key, page.url):
        raise web.Manual("Sign in to the marketplace.")
    platform = NAMES[acct.platform]
    if web.click_named(page, rf"^(?:Connect|Link|Add) {platform}$"):
        return
    if web.click_named(page, START):
        page.wait_for_timeout(350)
        if safe(key, page.url) and web.click_named(page, rf"^(?:(?:Connect|Link|Add) )?{platform}$"):
            return
    raise web.Manual(f"Open {MARKETS[key].name} and choose Link {platform}.")


def _ordinary_scopes(platform, scopes: str) -> bool:
    allowed = {
        "youtube": {"openid", "email", "profile", "youtube.readonly", "yt-analytics.readonly",
                    "userinfo.email", "userinfo.profile"},
        "instagram": {"user_profile", "user_media", "instagram_basic", "instagram_manage_insights",
                      "instagram_business_basic", "instagram_business_manage_insights"},
        "tiktok": {"user.info.basic", "user.info.profile", "user.info.stats", "video.list"},
    }
    scope = set(re.split(r"[,\s]+", scopes.replace("https://www.googleapis.com/auth/", "").strip()))
    return bool(scopes) and scope <= allowed[platform]


def _oauth_parts(key, entry, acct, url):
    target = urlsplit(url)
    q = parse_qs(target.query)
    if not web.safe_origin(url, {CLIENT[acct.platform], *web.SOCIAL_HOSTS[acct.platform]}, entry):
        return None
    if not re.search(r"/(?:oauth2?|authorize)(?:/|$)", target.path, re.I):
        return None
    redirect = q.get("redirect_uri", [""])[0]
    state = q.get("state", [""])[0]
    if (not safe(key, redirect) or not state or not q.get("client_id")
            or not _ordinary_scopes(acct.platform, q.get("scope", [""])[0])):
        return None
    return redirect, state


def _same_callback(url: str, redirect: str, state: str) -> bool:
    actual, expected = urlsplit(url), urlsplit(redirect)
    params = parse_qs(actual.query)
    return (
        (actual.scheme, actual.netloc, actual.path) == (expected.scheme, expected.netloc, expected.path)
        and params.get("state") == [state] and len(params.get("code", [])) == 1
        and all(params.get(k) == v for k, v in parse_qs(expected.query).items())
    )


def _stay(route):
    """End a held navigation and keep the page. An aborted one shows an error page that Chrome reloads by itself,
    which would open the held address in this session once the route is gone."""
    route.fulfill(status=204, body="")


def _route_navigation(route, allowed, external, is_callback=lambda url: False):
    """Check every redirect before allowing the browser to navigate."""
    response = route.fetch(max_redirects=0, timeout=8000)
    location = response.headers.get("location")
    if response.status not in (301, 302, 303, 307, 308) or not location:
        route.fulfill(response=response)
        return
    target = urljoin(route.request.url, location)
    if is_callback(target) or not allowed(target):
        external(target)
        _stay(route)
        return
    if response.status in (307, 308) and route.request.method != "GET":
        route.abort()
        return
    # A fresh navigation is routed again. Native redirect chains can skip the route handler.
    route.fulfill(status=200, content_type="text/html", body=(
        '<meta http-equiv="refresh" content="0;url=' + html.escape(target, quote=True) + '">'
    ))


def _oauth(key, market_ctx, market_page, social_ctx, acct, social_entry, cancelled, *, handoff=False):
    from playwright.sync_api import Error

    request_urls = []

    def intercept(route):
        request = route.request
        if not request.is_navigation_request():
            route.continue_()
            return
        if _oauth_parts(key, social_entry, acct, request.url):
            request_urls.append(request.url)
            _stay(route)
            return
        if not safe(key, request.url):
            route.abort()
            return
        def oauth_url(url):
            return _oauth_parts(key, social_entry, acct, url) is not None

        def capture_provider(url):
            if oauth_url(url):
                request_urls.append(url)

        _route_navigation(route, lambda url: safe(key, url), capture_provider, oauth_url)

    market_ctx.route("**/*", intercept)
    try:
        try:
            _start_link(key, market_page, acct)
        except Error:
            if not request_urls:
                raise
        for _ in range(12):
            if request_urls:
                break
            market_page.wait_for_timeout(250)
    finally:
        market_ctx.unroute("**/*", intercept)

    if len(set(request_urls)) != 1:
        raise web.Manual("Review and finish the connection in the marketplace tab.")
    url = request_urls[0]
    redirect, state = _oauth_parts(key, social_entry, acct, url)
    provider = social_ctx.new_page()
    callback = []

    provider_safe = lambda url: (
        web.safe_origin(url, web.SOCIAL_HOSTS[acct.platform], social_entry) and not safe(key, url)
        or web.local_entry(social_entry) and web.safe_origin(url, set(), social_entry)
    )

    def capture(url):
        if _same_callback(url, redirect, state):
            callback.append(url)

    def hand_back(route):
        request = route.request
        if _same_callback(request.url, redirect, state):
            capture(request.url)
            _stay(route)
        elif not request.is_navigation_request():
            route.continue_()
        elif provider_safe(request.url):
            _route_navigation(route, provider_safe, capture, lambda candidate: _same_callback(candidate, redirect, state))
        else:
            route.abort()

    provider.route("**/*", hand_back)
    try:
        try:
            web.go(provider, url)
        except Error:
            if not callback:
                raise
        # A callback before the account and consent checks is ambiguous. Never send it on.
        if callback:
            raise web.Manual("Confirm the account in the marketplace tab.")
        picked = False
        google_selected = False
        approved = False
        if handoff:
            web.reveal(social_ctx, provider, social_entry)
        end = time.monotonic() + (450 if handoff else 10)
        handle = signin._norm_handle(acct.handle)
        expected = re.escape(handle)
        while time.monotonic() < end and not provider.is_closed():
            if cancelled():
                return False
            if callback and approved:
                web.go(market_page, callback[0])
                return True
            if not web.safe_origin(provider.url, web.SOCIAL_HOSTS[acct.platform], social_entry):
                raise web.Manual("Finish approving access in the marketplace tab.")
            copy = web.visible_text(provider)
            if web.security_step(provider, acct.platform, copy) or web.unique_visible(provider.locator(web.PASSWORD)):
                if handoff:
                    provider.wait_for_timeout(350)
                    continue
                if acct.platform == "instagram" and web.unique_visible(provider.locator(web.PASSWORD)):
                    raise ProviderSigninRequired("Instagram needs your password again on its access page.")
                raise ProviderSigninRequired("Finish the security check on the access page.")
            choice = web.unique_visible(provider.get_by_role("button", name=re.compile(rf"^@?{expected}$", re.I)))
            if choice is None:
                choice = web.unique_visible(provider.locator('[data-account-handle]').filter(
                    has_text=re.compile(rf"^\s*@?{expected}\s*$", re.I)
                ))
            if choice is not None and not picked and not approved:
                picked = True
                choice.click(timeout=web.ACTION_MS)
                continue
            if acct.platform == "youtube" and not google_selected and not approved:
                url = urlsplit(provider.url)
                if url.netloc == "accounts.google.com" and "accountchooser" in url.path.casefold():
                    google_account = web.unique_visible(provider.locator("[data-identifier][role='link'], [data-identifier][role='button']"))
                    if google_account is not None:
                        google_selected = True
                        google_account.click(timeout=web.ACTION_MS)
                        continue
            if not approved:
                client = re.search(rf"\b{re.escape(MARKETS[key].name)}\b", copy, re.I)
                subject = web.unique_visible(provider.locator('[data-current-account-handle], [data-consent-handle]'))
                named = subject and (subject.get_attribute("data-current-account-handle") or subject.get_attribute("data-consent-handle"))
                identity = signin._norm_handle(named) == handle or bool(web.unique_visible(provider.get_by_role(
                    "heading", name=re.compile(rf"(?:access to|continue as|signed in as) @?{expected}$", re.I)
                )))
                if client and identity:
                    approved = web.click_named(provider, r"^(?:Allow|Authorize|Approve|Continue|Continue as @?" + expected + r")$")
            provider.wait_for_timeout(250)
    finally:
        provider.close()
    raise web.Manual("Choose the account and review the permissions in the marketplace tab.")


EDITOR_TRIES = 20
SAVE_WAITS_MS = (700, 2000, 4000)


def _editor(acct, social_entry):
    if web.local_entry(social_entry):
        return os.environ.get(f"AUTOCLIP_CONNECT_EDIT_{acct.platform.upper()}", urljoin(social_entry, "/edit"))
    return {
        "youtube": f"https://studio.youtube.com/channel/{acct.channel_id}/editing/profile",
        "instagram": "https://www.instagram.com/accounts/edit/",
        "tiktok": f"https://www.tiktok.com/@{acct.handle}",
    }[acct.platform]


def _edit_fields(acct, page, social_entry):
    if not web.safe_origin(page.url, web.SOCIAL_HOSTS[acct.platform], social_entry):
        raise web.Manual("Open the social profile editor and check the account.")
    opened = acct.platform != "tiktok"
    field = None
    for turn in range(EDITOR_TRIES):  # the editor builds its fields after the page itself has loaded
        if turn:
            page.wait_for_timeout(500)
        opened = opened or bool(web.click_named(page, r"^Edit profile$"))
        field = web.unique_visible(page.locator(
            'textarea[name="bio"], textarea[name="description"], textarea#biography, '
            'textarea[aria-label="Bio"], textarea[aria-label="Description"], '
            '#description-container textarea, ytcp-channel-description textarea'
        ))
        if field is None:
            field = web.unique_visible(page.get_by_role("textbox", name=re.compile(r"^(?:Bio|Description)$", re.I)))
        if field is not None:
            break
    if field is None or field.evaluate("(e) => e.tagName !== 'TEXTAREA' && e.tagName !== 'INPUT'"):
        raise web.Manual("Open the social profile editor to finish verification.")
    return field


def _write_bio(acct, page, entry, field, value):
    field.fill(value, timeout=web.ACTION_MS)
    if field.input_value() != value or not web.click_named(page, r"^(?:Save|Submit|Publish)$"):
        raise web.Manual("Check the description in the social profile editor.")
    for wait in SAVE_WAITS_MS:  # a slow site needs a moment to store it: read it back before giving up
        page.wait_for_timeout(wait)
        web.go(page, _editor(acct, entry))
        if _edit_fields(acct, page, entry).input_value() == value:
            return
    raise web.Manual("Check the description in the social profile editor.")


class RestoreRequired(web.Manual):
    """The user edited the profile while verification was in progress."""


def _restore(acct, social_page, social_entry, journal):
    data = json.loads(journal.read_text(encoding="utf-8"))
    web.go(social_page, _editor(acct, social_entry))
    field = _edit_fields(acct, social_page, social_entry)
    current = field.input_value()
    if current == data["temporary"]:
        _write_bio(acct, social_page, social_entry, field, data["old"])
    elif current != data["old"]:
        token = re.escape(data["temporary"].rsplit("\n", 1)[-1])
        if re.search(rf"(?<![A-Za-z0-9]){token}(?![A-Za-z0-9])", current):
            raise RestoreRequired("The profile changed. Remove the verification code in the profile editor.")
    journal.unlink()


def _public_url(acct, entry):
    if web.local_entry(entry):
        return urljoin(entry, "/public")
    if acct.platform == "youtube":
        return f"https://www.youtube.com/channel/{acct.channel_id}/about"
    return f"https://www.instagram.com/{signin._norm_handle(acct.handle)}/"


def _public_code(page, acct, entry, code, deadline, cancelled):
    url = _public_url(acct, entry)
    token = re.compile(rf"(?<![A-Za-z0-9]){re.escape(code)}(?![A-Za-z0-9])")
    while time.monotonic() < deadline and not cancelled():
        try:
            web.go(page, url)
            if web.safe_origin(page.url, web.SOCIAL_HOSTS[acct.platform], entry):
                if acct.platform == "youtube":
                    web.click_named(page, r"^(?:more|about this channel|description)$")
                candidates = page.locator(
                    'meta[name="description"], meta[property="og:description"], '
                    '[data-public-bio], #description, #description-container, header, [role="dialog"]'
                )
                for node in candidates.all():
                    if node.get_attribute("content") is not None:
                        value = node.get_attribute("content")
                    elif node.is_visible():
                        value = node.inner_text(timeout=web.ACTION_MS)
                    else:
                        continue
                    if token.search(value):
                        return True
        except Exception:
            # A page that cannot be read never proves public visibility.
            pass
        page.wait_for_timeout(2000 if web.local_entry(entry) else 3000)
    return False


def _reload_accounts(key, page):
    # The previous callback/dialog is transient and sometimes reopens empty.
    web.go(page, entry_for(key))
    account_page(key, page)


def _await_proof(key, page, acct, deadline, cancelled):
    while time.monotonic() < deadline and not cancelled():
        _reload_accounts(key, page)
        for _ in range(4):
            if _proof(key, page, acct):
                return True
            if cancelled() or time.monotonic() >= deadline:
                return False
            page.wait_for_timeout(350)
    return False


def _bio(key, market_page, social_page, acct, social_entry, journal, cancelled, driver):
    if acct.platform == "youtube" and not acct.channel_id:
        raise web.Manual("Choose the YouTube channel before linking.")
    issued = time.monotonic()
    _start_link(key, market_page, acct)
    market_page.wait_for_timeout(350)
    if not safe(key, market_page.url):
        raise web.Manual("Finish verification in the marketplace tab.")
    username = web.unique_visible(market_page.locator('input[name="handle"], input[name="username"]'))
    if username is not None:
        username.fill(acct.handle)
        web.click_named(market_page, r"^(?:Continue|Get(?: verification)? code|Generate code)$")
        market_page.wait_for_timeout(350)
    verify = r"^I(?:'|’)ve Added the Code$"
    marked = web.unique_visible(market_page.locator('[data-verification-code], code'))
    code = (marked.get_attribute("data-verification-code") or marked.inner_text()).strip() if marked is not None else ""
    if not re.fullmatch(r"[A-Za-z0-9]{8}", code):
        copy = web.visible_text(market_page)
        choices = re.findall(r"(?:verification code|your code)\s*:?\s*([A-Za-z0-9]{8})\b", copy, re.I)
        code = choices[0] if len(choices) == 1 else ""
    if not code or cancelled():
        raise web.Manual("Open the marketplace to get its profile verification code.")
    web.go(social_page, _editor(acct, social_entry))
    field = _edit_fields(acct, social_page, social_entry)
    old = field.input_value()
    temporary = old + ("\n" if old else "") + code
    limit = field.get_attribute("maxlength")
    if limit and limit.isdigit() and len(temporary.encode("utf-16-le")) // 2 > int(limit):
        raise web.Manual("Make room for the verification code in the profile editor.")
    journal.parent.mkdir(parents=True, exist_ok=True)
    from .appbridge import _atomic_write

    _atomic_write(journal, json.dumps({"old": old, "temporary": temporary}))
    try:
        _write_bio(acct, social_page, social_entry, field, temporary)
        deadline = issued + MARKETS[key].code_ttl
        with web.public_page(driver) as public:
            if not _public_code(public, acct, social_entry, code, min(deadline, time.monotonic() + 95), cancelled):
                if cancelled():
                    return False
                raise web.Manual("The verification code did not appear on your public profile.")
        if cancelled() or time.monotonic() >= deadline or not safe(key, market_page.url):
            return False
        if not web.click_named(market_page, verify):
            raise web.Manual("Open the marketplace to finish verification.")
        end = min(deadline, time.monotonic() + 25)
        # Let the marketplace finish reading before closing the verification dialog.
        while time.monotonic() < end and not cancelled():
            if _proof(key, market_page, acct) or not market_page.get_by_role("button", name=re.compile(verify)).count():
                break
            market_page.wait_for_timeout(400)
        return _await_proof(key, market_page, acct, min(deadline, time.monotonic() + 45), cancelled)
    finally:
        _restore(acct, social_page, social_entry, journal)


class ProviderSigninRequired(web.Manual):
    """The provider needs the user on the access page."""


class MarketSigninRequired(web.Manual):
    """The marketplace itself needs sign-in."""


class SigninRequired(web.Manual):
    """The saved social session did not prove the intended identity."""


def run_pair(cfg, key, acct, work_dir: Path, cancelled, *, restore_only=False, handoff=False):
    from playwright.sync_api import sync_playwright

    from . import appbridge

    key = canonical(key) or key
    market = MARKETS[key]
    entry = entry_for(key)
    social_entry = signin.login_url(acct.platform)
    proof_entry = signin.check_url_override(acct.platform) or appbridge.CHECK_URLS[acct.platform]
    if acct.platform == "youtube" and acct.channel_id and not web.local_entry(social_entry):
        proof_entry = f"https://studio.youtube.com/channel/{acct.channel_id}"
    journal = work_dir / "restore.json"

    with browser.browser_locks(cfg.home, acct.id, wait_seconds=0), sync_playwright() as driver:
        with web.open_profile(cfg, acct.profile_dir, social_entry, proxy=acct.proxy, driver=driver) as (social_ctx, social):
            web.go(social, proof_entry)
            social.wait_for_timeout(400)
            seen = web.verified_identity(acct.platform, social_ctx, social, social_entry)
            stable = acct.channel_id if acct.platform == "youtube" else acct.platform_user_id
            if not web.identity_matches(seen, acct.handle, stable):
                raise SigninRequired(f"Sign in as @{acct.handle} before linking.")
            if journal.exists():
                _restore(acct, social, social_entry, journal)
            if cancelled() or restore_only:
                return False
            with web.open_profile(cfg, profile(cfg, key), entry, driver=driver) as (market_ctx, page):
                _reload_accounts(key, page)
                if market_signin_state(key, page) == connections._P_LOGIN:
                    raise MarketSigninRequired(f"Sign in to {market.name} to continue.")
                if _proof(key, page, acct):
                    connected = True
                elif cancelled():
                    return False
                elif market.method == "manual":
                    raise web.Manual(f"Link @{acct.handle} on {market.name}.")
                elif market.method == "bio":
                    connected = _bio(key, page, social, acct, social_entry, journal, cancelled, driver)
                else:
                    clicked = _oauth(key, market_ctx, page, social_ctx, acct, social_entry, cancelled, handoff=handoff)
                    connected = clicked and _await_proof(key, page, acct, time.monotonic() + 15, cancelled)
                if not connected:
                    if cancelled():
                        return False
                    raise web.Manual(f"Check the connection for @{acct.handle} on {market.name}.")
    if key in connections.MARKETPLACES and not web.local_entry(entry):
        with appbridge._rw_db(cfg) as conn:
            connections.refresh_linked_accounts(conn, cfg, key)
    return True
