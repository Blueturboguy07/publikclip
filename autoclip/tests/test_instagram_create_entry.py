"""Instagram create entry in wide and collapsed layouts, and the speech-model child env (spec only).

Spec: igfix-spec.md sections A (Instagram "New post" in a narrow window) and B (pipeline env).

Harness. conftest.py swaps patchright for a recording fake, which cannot show a page. This module loads the
REAL patchright (the one in the project venv), drives the REAL Chrome (headless, channel "chrome") and serves
fake instagram.com pages from request interception (no network): the logged-in home feed with a given nav,
a create dialog (file input, wizard header, caption editor), and a configure response. The poster's public
entry point `autoclip.post.post(...)` and the real `browser.open_profile` run unchanged; only the library
import is redirected to a thin shim that forces headless and installs the fake site on the new context.
Human pauses (`browser.pause`, `browser.presence`) are zeroed so timing assertions see only real waits.

What the fake page reports (events, via tiny beacon requests): load, create_click (which entry), decoy_click,
menu_post, turn_on, not_now, selected (file chosen in the create dialog = the create step is passed),
configure (Share was pressed). After the file is chosen the page offers a three step wizard and answers the
Share request with a failure, so the flow ends quickly with status "unknown" (never a real post).

Not covered here: nothing in the spec is out of reach of this harness. The "small menu with Post" case is
tested as the spec words it (choose it when it appears).
"""
from __future__ import annotations

import contextlib
import re
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import make_campaign

HOME = "www.instagram.com"
ACCOUNT_HANDLE = "ig1_account"
OTHER_HANDLE = "other_account"
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da6360000002"
    "0001e221bc330000000049454e44ae426082"
)
SVG_NEW_POST = '<svg aria-label="New post" role="img" width="24" height="24" viewBox="0 0 24 24"><path d="M3 3h18v18H3z"/></svg>'
SVG_DECOY = '<svg aria-label="{}" role="img" width="24" height="24" viewBox="0 0 24 24"><path d="M3 3h18v18H3z"/></svg>'
ERROR_TEXT = "create entry not found (wide and collapsed layouts tried)"

# ------------------------------------------------------------------------------------------------ the fake site
HOME_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Instagram</title>
<style>body{margin:0;font:14px sans-serif} nav{display:flex;flex-direction:column;gap:12px;padding:12px;width:__NAVW__}
nav a,nav [role=button],nav [role=link],nav button{display:inline-flex;gap:8px;align-items:center;cursor:pointer;
background:none;border:0;padding:4px;color:#000;text-decoration:none}
#root [role=dialog]{position:fixed;left:300px;top:60px;width:500px;height:400px;background:#eee;border:1px solid #888;z-index:50}
#overlay{position:fixed;left:0;top:0;right:0;bottom:0;background:rgba(0,0,0,.5);z-index:9999}
#overlay [role=dialog]{background:#fff;margin:100px auto;width:400px;padding:20px}
.hidden-label{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);clip-path:inset(50%);white-space:nowrap}
.hidden-label.fade{position:static;width:auto;height:auto;clip:auto;clip-path:none;opacity:0}
body[data-hover] nav:hover .hidden-label{position:static;width:auto;height:auto;clip:auto;clip-path:none;opacity:1;overflow:visible}
.label{display:none}
body[data-label-hover] nav:hover .label{display:inline}
[role=menu]{position:fixed;left:80px;top:300px;background:#fff;border:1px solid #444;padding:8px;z-index:60}
#flyout{position:fixed;left:80px;top:300px;background:#fff;border:1px solid #444;padding:8px;z-index:60;width:160px}
#flyout > *{display:flex;gap:8px;align-items:center;padding:6px;cursor:pointer;color:#000;text-decoration:none}
</style></head><body>
<nav>
  <a href="/direct/inbox/">Messages</a>
  __NAV__
</nav>
<div id="root"></div>
__LAUNCHER__
<script>
const beacon = (name, d) => fetch('/__t/' + name + '?d=' + encodeURIComponent(d || '') + '&t=' + Date.now(), {keepalive: true}).catch(() => {});
beacon('load', innerWidth);
const root = document.getElementById('root');
function openDialog() {
  const dlg = document.createElement('div');
  dlg.setAttribute('role', 'dialog');
  dlg.innerHTML = '<div class="_ac76"><div role="heading" aria-level="1" id="h">Create new post</div></div>' +
                  '<input type="file" accept="video/mp4,video/quicktime">';
  root.appendChild(dlg);
  let stage = 0;
  dlg.querySelector('input').addEventListener('change', (e) => {
    beacon('selected', e.target.files.length ? e.target.files[0].name : '');
    const head = dlg.querySelector('._ac76');
    head.querySelector('[role=heading]').textContent = 'Crop';
    const b = document.createElement('div');
    b.setAttribute('role', 'button'); b.tabIndex = 0; b.textContent = 'Next'; b.id = 'primary';
    head.appendChild(b);
    b.addEventListener('click', () => {
      if (stage === 0) { head.querySelector('[role=heading]').textContent = 'Edit'; stage = 1; }
      else if (stage === 1) {
        head.querySelector('[role=heading]').textContent = 'Caption'; b.textContent = 'Share'; stage = 2;
        const ed = document.createElement('div');
        ed.setAttribute('contenteditable', 'true'); ed.setAttribute('role', 'textbox');
        ed.setAttribute('data-lexical-editor', 'true'); ed.style.cssText = 'border:1px solid #000;min-height:40px;margin:8px';
        dlg.appendChild(ed);
      } else if (stage === 2) {
        beacon('configure');
        fetch('/api/v1/media/configure/', {method: 'POST', body: '{}'});
        stage = 3;
      }
    });
  });
}
function openMenu() {
  const m = document.createElement('div');
  m.setAttribute('role', 'menu');
  m.innerHTML = '<a role="menuitem" href="#" id="postItem">Post</a>';
  root.appendChild(m);
  m.querySelector('#postItem').addEventListener('click', (e) => { e.preventDefault(); beacon('menu_post'); m.remove(); openDialog(); });
}
// A flyout after the create entry (live site): plain divs, no menu role, items "Post", "Live video" and "Ad" that
// all have the same structure. The create entry toggles it: a second click closes it.
function toggleFlyout() {
  const ex = document.getElementById('flyout');
  if (ex) { ex.remove(); beacon('flyout_closed'); return; }
  const kind = document.body.getAttribute('data-flyout');
  const f = document.createElement('div');
  f.id = 'flyout';
  for (const label of ['Post', 'Live video', 'Ad']) {
    const svg = '<svg aria-label="' + label + '" role="img" width="24" height="24"></svg>';
    const item = document.createElement(kind === 'link' ? 'a' : 'div');
    if (kind === 'link') {
      item.setAttribute('href', '#'); item.setAttribute('role', 'link');
      item.innerHTML = '<div>' + svg + '<span>' + label + '</span></div>';
    } else {
      item.setAttribute('role', 'button');
      item.innerHTML = svg;
    }
    item.tabIndex = 0;
    item.addEventListener('click', (e) => {
      e.preventDefault();
      if (label !== 'Post') { beacon('decoy_click', 'flyout:' + label); return; }
      beacon('menu_post');
      if (document.body.hasAttribute('data-flyout-dead')) return;  // the Post item does nothing
      f.remove(); openDialog();
    });
    f.appendChild(item);
  }
  root.appendChild(f);
  beacon('flyout_open');
}
function onCreate() {
  if (document.body.hasAttribute('data-flyout')) toggleFlyout();
  else if (document.body.hasAttribute('data-menu')) openMenu();
  else openDialog();
}
if (document.body.hasAttribute('data-flyout-open')) toggleFlyout();
document.querySelectorAll('[data-create]').forEach((el) => {
  el.addEventListener('click', (e) => {
    e.preventDefault();
    beacon('create_click', el.tagName.toLowerCase() + ':' + (el.getAttribute('role') || ''));
    onCreate();
  });
});
// live markup has no data-create: any link or button whose subtree holds the svg "New post" is the create entry
document.addEventListener('click', (e) => {
  const el = e.target.closest && e.target.closest('a,button,[role=link],[role=button]');
  if (!el || el.hasAttribute('data-create') || !el.querySelector('svg[aria-label="New post"]')) return;
  e.preventDefault();
  beacon('create_click', el.tagName.toLowerCase() + ':' + (el.getAttribute('role') || ''));
  onCreate();
});
if (document.body.hasAttribute('data-rerender')) {
  setTimeout(() => {
    const old = document.querySelector('[aria-describedby=t1]');
    if (old) { old.replaceWith(old.cloneNode(true)); beacon('rerender'); }
  }, 200);
}
document.querySelectorAll('[data-decoy]').forEach((el) => {
  el.addEventListener('click', (e) => { e.preventDefault(); beacon('decoy_click', el.getAttribute('data-decoy')); });
});
const notNow = document.getElementById('notnow');
if (notNow) {
  notNow.addEventListener('click', () => { beacon('not_now'); document.getElementById('overlay').remove(); });
  document.getElementById('turnon').addEventListener('click', () => { beacon('turn_on'); document.getElementById('overlay').remove(); });
}
</script></body></html>"""

LAUNCHER = """<div id="overlay"><div role="dialog" aria-label="Turn on notifications">
<img src="/images/instagram/xig/ico/xxhdpi_launcher.png" width="48" height="48" alt="">
<p>Turn on notifications?</p>
<div class="_a9-z"><button id="turnon">Turn On</button><button id="notnow">Not Now</button></div></div></div>"""

DECOYS = (
    '<a href="/explore/" data-decoy="explore">' + SVG_DECOY.format("Explore") + "</a>"
    '<a href="#" data-decoy="notifications">' + SVG_DECOY.format("Notifications") + "</a>"
    '<a href="#" data-decoy="search">' + SVG_DECOY.format("Search") + "</a>"
)


def _profile_nav(handle: str) -> str:
    clean = handle.lstrip("@")
    return (
        f'<a href="/{clean}/" role="link">'
        f'<div aria-selected="false"><img src="/images/avatar.png" alt="{clean}\'s profile picture"></div>'
        f'<span>Profile</span></a>'
    )


class Site:
    """The fake instagram.com. `nav` is the HTML of the create entry (or "" for none)."""

    def __init__(self, nav: str, *, launcher: bool = False, menu: bool = False, wide: bool = False,
                 hover: bool = False, rerender: bool = False, label_hover: bool = False,
                 flyout: str | None = None, flyout_open: bool = False, flyout_dead: bool = False,
                 handle: str | None = ACCOUNT_HANDLE):
        self.nav, self.launcher, self.menu, self.wide = nav, launcher, menu, wide
        self.hover, self.rerender, self.label_hover = hover, rerender, label_hover
        self.flyout, self.flyout_open, self.flyout_dead = flyout, flyout_open, flyout_dead
        self.handle = handle
        self.events: list[tuple[str, str, float]] = []
        self.configure_calls: list[str] = []
        self.launch_kwargs: list[dict] = []

    # --- html
    def html(self) -> str:
        profile = _profile_nav(self.handle) if (self.handle and "profile picture" not in self.nav) else ""
        body = HOME_HTML.replace("__NAV__", profile + DECOYS + self.nav).replace("__LAUNCHER__", LAUNCHER if self.launcher else "")
        body = body.replace("__NAVW__", "244px" if self.wide else "72px")
        if self.menu:
            body = body.replace("<body>", "<body data-menu>")
        if self.hover:
            body = body.replace("<body", "<body data-hover", 1)
        if self.rerender:
            body = body.replace("<body", "<body data-rerender", 1)
        if self.label_hover:
            body = body.replace("<body", "<body data-label-hover", 1)
        if self.flyout:
            body = body.replace("<body", f'<body data-flyout="{self.flyout}"', 1)
        if self.flyout_open:
            body = body.replace("<body", "<body data-flyout-open", 1)
        if self.flyout_dead:
            body = body.replace("<body", "<body data-flyout-dead", 1)
        return body

    # --- events
    def names(self) -> list[str]:
        return [e[0] for e in self.events]

    def first(self, name: str):
        return next((e for e in self.events if e[0] == name), None)

    # --- wiring
    def install(self, ctx) -> None:
        ctx.add_cookies([{"name": "ds_user_id", "value": "4242", "url": f"https://{HOME}/"}])
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != HOME:
            route.abort()
            return
        if u.path.startswith("/__t/"):
            q = parse_qs(u.query)
            self.events.append((u.path[len("/__t/"):], (q.get("d") or [""])[0], float((q.get("t") or ["0"])[0]) / 1000.0))
            route.fulfill(status=204, body="")
        elif u.path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.html())
        elif u.path.startswith("/images/"):
            route.fulfill(status=200, content_type="image/png", body=PNG)
        elif u.path.startswith("/api/v1/media/configure"):
            self.configure_calls.append(route.request.url)
            route.fulfill(status=200, content_type="application/json", body='{"status": "fail", "message": "fake"}')
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


@pytest.fixture(autouse=True)
def guards():
    """Override of conftest's guard: this module needs a real browser (subprocess and sockets for the driver)."""
    return None


@pytest.fixture
def env(make_env):
    import yaml

    e = make_env()
    accounts_path = e.home / "accounts.yaml"
    doc = yaml.safe_load(accounts_path.read_text(encoding="utf-8"))
    for row in doc.get("accounts", []):
        if row.get("id") == "ig1":
            row["handle"] = ACCOUNT_HANDLE
    accounts_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    acct = e.cfg.account("ig1")
    assert acct is not None
    acct.handle = ACCOUNT_HANDLE
    return e


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "clip-001.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    return p


@pytest.fixture
def ig(env, video, monkeypatch):
    """ig(site) -> PostResult, running the real post() against the fake site in a real headless Chrome."""
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    counter = [0]

    def run(site: Site):
        import autoclip.post as postmod

        from realbrowser import patched_browser

        with patched_browser(monkeypatch, site):
            counter[0] += 1
            result = postmod.post(
                cfg=env.cfg, platform="instagram", account_id="ig1", video_path=str(video), caption="hi",
                hashtags=[], cover_path=None, idempotency_key=f"igfix-{counter[0]}",
            )
        run.site = site
        return result

    return run


def evidence_pages(result) -> list:
    d = result.evidence_dir
    assert d, "no evidence directory on the result"
    from pathlib import Path

    return sorted(Path(d).glob("*.html"))


def assert_past_create_step(site: Site, result) -> None:
    assert "selected" in site.names(), f"the create dialog never received the file; events={site.names()} result={result}"
    assert "create entry not found" not in (getattr(result, "error", "") or "")
    assert "decoy_click" not in site.names(), f"clicked an unrelated nav icon: {site.events}"


# ------------------------------------------------------------------------------------------------ nav variants
def collapsed(kind: str) -> str:
    """Collapsed left nav: the only create entry is an svg aria-label="New post" inside a clickable ancestor."""
    inner = f'<span><div>{SVG_NEW_POST}</div></span>'  # nested wrappers: the clickable ancestor is not the direct parent
    if kind == "a":
        return f'<a href="#" data-create>{inner}</a>'
    if kind == "button":
        return f"<button data-create>{inner}</button>"
    if kind == "role-button":
        return f'<div role="button" tabindex="0" data-create>{inner}</div>'
    if kind == "role-link":
        return f'<div role="link" tabindex="0" data-create>{inner}</div>'
    raise AssertionError(kind)


WIDE = {
    "link-text-Create": '<a href="#" role="link" data-create><span>Create</span></a>',
    "link-text-Create-with-icon": f'<a href="#" role="link" data-create>{SVG_NEW_POST}<span>Create</span></a>',
    "link-aria-New-post": '<a href="#" role="link" aria-label="New post" data-create><span>+</span></a>',
    "button-aria-New-post": '<button aria-label="New post" data-create><span>+</span></button>',
    "button-text-Create": '<button data-create>Create</button>',
}


# ------------------------------------------------------------------------------------------------ 1. collapsed
@pytest.mark.parametrize("kind", ["a", "button", "role-button", "role-link"])
def test_collapsed_nav_only_an_svg_new_post_icon_gets_past_the_create_step(ig, kind):
    site = Site(collapsed(kind))
    result = ig(site)
    assert_past_create_step(site, result)
    click = site.first("create_click")
    assert click is not None and click[1].split(":")[0] in {"a", "button", "div"}  # the ancestor, never the svg itself


def test_collapsed_entry_hidden_wide_link_is_skipped_and_the_visible_icon_is_clicked(ig):
    hidden_wide = '<a href="#" role="link" style="display:none" data-decoy="hidden-create"><span>Create</span></a>'
    site = Site(hidden_wide + collapsed("a"))
    result = ig(site)
    assert_past_create_step(site, result)
    assert site.first("create_click") is not None


def test_collapsed_entry_opens_a_menu_with_post_and_post_is_chosen(ig):
    site = Site(collapsed("role-button"), menu=True)
    result = ig(site)
    assert "menu_post" in site.names(), f"menu appeared but 'Post' was not chosen; events={site.names()}"
    assert_past_create_step(site, result)


# ------------------------------------------------------------------------------------------------ 2. wide
@pytest.mark.parametrize("variant", sorted(WIDE))
def test_wide_layout_create_entry_still_works(ig, variant):
    site = Site(WIDE[variant], wide=True)
    result = ig(site)
    assert_past_create_step(site, result)


DIRECT_GROUP = (  # live 2026-12-22, class names dropped: no "New post" entry, three direct links in a labelled group
    '<div role="group" aria-labelledby="cn"><div id="cn"><span>Create new</span></div>'
    + "".join(
        f'<span><div><a href="#" role="link" tabindex="0" {attr}><div aria-selected="false">{SVG_DECOY.format(label)}'
        f'</div><span class="label">{label}</span></a></div></span>'
        for label, attr in (("Post", "data-create"), ("Live video", 'data-decoy="live"'), ("Ad", 'data-decoy="ad"')))
    + "</div>"
)


def test_live_create_new_group_post_link_opens_the_dialog_with_exactly_one_click(ig):
    site = Site(DIRECT_GROUP)
    result = ig(site)
    assert_past_create_step(site, result)
    assert site.names().count("create_click") == 1, site.events


def test_a_post_icon_outside_a_nav_group_is_not_a_create_entry(ig):
    site = Site('<a href="#" role="link" data-decoy="feed-post">' + SVG_DECOY.format("Post") + "</a>")
    result = ig(site)
    assert ERROR_TEXT in (result.error or "")
    assert "decoy_click" not in site.names(), site.events


def test_wide_layout_with_menu_chooses_post(ig):
    site = Site(WIDE["link-text-Create"], wide=True, menu=True)
    result = ig(site)
    assert "menu_post" in site.names()
    assert_past_create_step(site, result)


# ------------------------------------------------------------------------------------------------ live markup
# The create entry exactly as the live site served it when the create step failed: the link wraps the svg AND a
# "Create" label that is visually hidden in the collapsed nav (so the accessible name is "New post Create"), and the
# markup is not well formed (the div is never closed), so the browser repairs it: Chrome ends up with an EMPTY
# first <a> (no size, no name) followed by the div that holds a second <a> with the svg and the label. A locator for
# "the link" can therefore resolve to two elements, and the first one is useless.
LIVE_ENTRY = (
    '<span aria-describedby="t1"><a href="#" role="link" tabindex="0" class="x _a6hd"><div aria-selected="false">'
    '<svg aria-label="New post" role="img" width="24" height="24"></svg>'
    '<span class="hidden-label">Create</span></a></span>'
)


def test_live_markup_entry_with_a_visually_hidden_create_label_gets_past_the_create_step_quickly(ig):
    site = Site(LIVE_ENTRY)
    started = time.monotonic()
    result = ig(site)
    assert_past_create_step(site, result)
    assert time.monotonic() - started < 120
    load, selected = site.first("load"), site.first("selected")
    assert load and selected
    elapsed = selected[2] - load[2]
    assert elapsed < 10.0, f"create step took {elapsed:.1f}s (far under the old 30 s timeout is required)"
    assert site.first("create_click")[1].split(":")[0] == "a"


def test_live_markup_entry_in_a_nav_that_expands_on_hover_gets_past_the_create_step(ig):
    # The label becomes visible when the pointer is over the nav (the name stays "New post Create"). Moving the
    # pointer to the entry expands the nav and shifts the layout under it.
    site = Site(LIVE_ENTRY, hover=True)
    result = ig(site)
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0, "hover expansion must not cost the step its time"


def test_live_markup_entry_replaced_by_a_fresh_node_after_200_ms_still_gets_past_the_create_step(ig):
    # A re-render swaps the anchor for an identical new node 200 ms after first render; a locator bound to the old
    # node stops resolving, and a click must never wait out the whole step timeout on it.
    site = Site(LIVE_ENTRY, rerender=True)
    result = ig(site)
    assert "rerender" in site.names(), f"the page never re-rendered; events={site.names()}"
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0, "a node that stopped resolving must not hang the click for the step timeout"


def test_live_markup_entry_that_is_re_rendered_while_nav_expands_on_hover_still_gets_past(ig):
    site = Site(LIVE_ENTRY, hover=True, rerender=True)
    result = ig(site)
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0


# The leading theory of the live failure: in the collapsed nav the "Create" span is display:none (out of the
# accessibility tree, so the link's accessible name is exactly "New post"); the moment the pointer is over the nav
# (mouseenter, immediate, the whole nav is the hover area) the span is display:inline and the name becomes
# "New post Create". Anything that finds the link by one name and clicks it after moving the pointer there is
# holding a locator that stopped resolving. Well formed markup this time.
LIVE_ENTRY_LABEL_HIDDEN = (
    '<span aria-describedby="t1"><a href="#" role="link" tabindex="0" class="x _a6hd"><div aria-selected="false">'
    '<svg aria-label="New post" role="img" width="24" height="24"></svg>'
    '<span class="label">Create</span></div></a></span>'
)


def test_entry_whose_name_changes_from_new_post_to_new_post_create_when_the_pointer_enters_the_nav(ig):
    site = Site(LIVE_ENTRY_LABEL_HIDDEN, label_hover=True)
    started = time.monotonic()
    result = ig(site)
    assert_past_create_step(site, result)
    assert time.monotonic() - started < 120
    load, selected = site.first("load"), site.first("selected")
    assert load and selected
    elapsed = selected[2] - load[2]
    assert elapsed < 10.0, f"create step took {elapsed:.1f}s: a click must not wait out the step timeout on a name that changed"
    assert site.first("create_click")[1].split(":")[0] == "a"


def test_the_same_entry_with_the_label_never_shown_is_clicked_as_before(ig):
    # Control: no hover rule at all, so the name stays exactly "New post".
    site = Site(LIVE_ENTRY_LABEL_HIDDEN)
    result = ig(site)
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0


# ------------------------------------------------------------------------------------------------ live flyout
# After the create entry is clicked the live site opens a flyout (plain divs, no menu role) with three items of the
# same structure, accessible name "Post Post", "Live video Live video" and "Ad Ad" (link items: svg with aria-label
# plus a span with the same text; button items: only the svg). The flow must choose Post, never "Live video" or
# "Ad", and reach the file chooser. Clicking the create entry again closes the flyout (toggle).
FLYOUT_ENTRIES = {"live-entry": LIVE_ENTRY, "live-entry-label-hidden": LIVE_ENTRY_LABEL_HIDDEN}


def assert_post_chosen_from_flyout(site: Site, result) -> None:
    assert "flyout_open" in site.names(), f"the page never showed its flyout; events={site.names()}"
    assert "menu_post" in site.names(), f"the flyout appeared but 'Post' was not chosen; events={site.names()}"
    live_or_ad = [e for e in site.events if e[0] == "decoy_click"]
    assert not live_or_ad, f"clicked something other than Post in the flyout: {live_or_ad}"
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert load and selected
    assert selected[2] - load[2] < 15.0, f"file chooser reached after {selected[2] - load[2]:.1f}s (limit 15 s)"


@pytest.mark.parametrize("entry", sorted(FLYOUT_ENTRIES))
def test_flyout_with_link_items_post_is_chosen_and_the_file_chooser_is_reached_in_under_15_seconds(ig, entry):
    site = Site(FLYOUT_ENTRIES[entry], flyout="link")
    result = ig(site)
    assert_post_chosen_from_flyout(site, result)


@pytest.mark.parametrize("entry", sorted(FLYOUT_ENTRIES))
def test_flyout_whose_items_are_div_role_button_with_only_an_svg_post_is_chosen(ig, entry):
    site = Site(FLYOUT_ENTRIES[entry], flyout="button")
    result = ig(site)
    assert_post_chosen_from_flyout(site, result)


@pytest.mark.parametrize("kind", ["link", "button"])
def test_a_flyout_that_is_open_when_the_create_entry_is_clicked_is_toggled_closed_and_the_flow_still_completes(ig, kind):
    # Clicking the create entry a second time closes the flyout. Here the flyout is already open when the flow
    # clicks the entry, so that click closes it: the flow must cope (open it again or pick Post) and still finish.
    site = Site(LIVE_ENTRY, flyout=kind, flyout_open=True)
    result = ig(site)
    assert "flyout_closed" in site.names(), f"the create click never toggled the open flyout; events={site.names()}"
    assert_post_chosen_from_flyout(site, result)


def test_without_a_flyout_the_live_entry_opens_the_dialog_directly_as_before(ig):
    site = Site(LIVE_ENTRY)
    result = ig(site)
    assert "flyout_open" not in site.names() and "menu_post" not in site.names()
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0


@pytest.mark.parametrize("kind", ["link", "button"])
def test_when_the_posts_item_of_the_flyout_does_nothing_the_flow_fails_safe_with_evidence(ig, env, kind):
    from pathlib import Path

    site = Site(LIVE_ENTRY, flyout=kind, flyout_dead=True)
    result = ig(site)
    assert "menu_post" in site.names(), f"the flow never tried the Post item; events={site.names()}"
    assert [e for e in site.events if e[0] == "decoy_click"] == [], "must not try Live video or Ad instead"
    assert "selected" not in site.names()
    assert result.status == "failed_safe", result
    assert "upload dialog did not open after create (menu step tried)" in (result.error or ""), result.error
    assert result.evidence_dir, "no evidence directory on the result"
    names = sorted(p.name for p in Path(result.evidence_dir).iterdir())
    assert any("after-create-click" in n for n in names), f"no evidence saved after the create click: {names}"
    row = env.rows("SELECT status, error FROM posts WHERE idempotency_key=?", ("igfix-1",))
    assert row and row[0][0] == "failed_safe" and "upload dialog did not open after create" in (row[0][1] or "")


# ------------------------------------------------------------------------------------------------ 3. none at all
def test_no_create_entry_fails_safe_with_the_spec_error_and_saves_evidence(ig, env):
    site = Site("")
    result = ig(site)
    assert result.status == "failed_safe"
    assert ERROR_TEXT in (result.error or "")
    assert "selected" not in site.names() and "create_click" not in site.names()
    # post() saves a "home" page before the create step; the failure must add at least one more page dump
    assert len(evidence_pages(result)) >= 2, "no evidence saved at the create step failure"
    row = env.rows("SELECT status, error FROM posts WHERE idempotency_key=?", ("igfix-1",))
    assert row and row[0][0] == "failed_safe" and ERROR_TEXT in (row[0][1] or "")


def test_only_decoy_icons_in_the_nav_is_still_no_create_entry(ig):
    # Explore, Notifications and Search icons exist (they always do); none of them is a create entry.
    site = Site("")
    result = ig(site)
    assert result.status == "failed_safe" and ERROR_TEXT in (result.error or "")
    assert "decoy_click" not in site.names()


# ------------------------------------------------------------------------------------------------ 4. timing
@pytest.mark.parametrize("which", ["collapsed", "wide"])
def test_without_a_launcher_dialog_the_create_step_is_reached_in_well_under_the_old_30_seconds(ig, which):
    site = Site(collapsed("a") if which == "collapsed" else WIDE["link-text-Create"], wide=(which == "wide"))
    started = time.monotonic()
    result = ig(site)
    assert time.monotonic() - started < 120  # the whole flow ended (it stops at the fake Share failure)
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert load and selected
    elapsed = selected[2] - load[2]  # browser clock: page load to file chosen, human pauses are zeroed
    assert elapsed < 10.0, f"create step took {elapsed:.1f}s with no launcher dialog (old code waited 15 to 30 s)"


# ------------------------------------------------------------------------------------------------ 5. launcher
@pytest.mark.parametrize("which", ["collapsed", "wide"])
def test_a_launcher_icon_dialog_is_dismissed_and_the_flow_continues(ig, which):
    site = Site(collapsed("a") if which == "collapsed" else WIDE["link-text-Create"], launcher=True, wide=(which == "wide"))
    result = ig(site)
    assert "not_now" in site.names(), f"the launcher dialog was not dismissed; events={site.names()}"
    assert "turn_on" not in site.names(), "dismissing must not accept the notification prompt"
    assert site.names().index("not_now") < site.names().index("create_click")
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0, "dismissing the launcher dialog must not eat the step's time"


def test_a_launcher_dialog_does_not_cost_more_than_a_couple_of_seconds_beyond_the_plain_case(ig):
    site = Site(collapsed("a"), launcher=True)
    result = ig(site)
    assert_past_create_step(site, result)
    load, selected = site.first("load"), site.first("selected")
    assert selected[2] - load[2] < 10.0


# ------------------------------------------------------------------------------------------------ A5 window
def test_the_posting_window_is_at_least_1440_px_wide_when_the_screen_allows(ig):
    site = Site(collapsed("a"))
    ig(site)
    load = site.first("load")
    assert load is not None
    assert int(load[1]) >= 1440, f"page saw a {load[1]} px wide window"
    kw = site.launch_kwargs[0]
    assert kw.get("channel") == "chrome" and kw.get("user_data_dir"), "profile and channel launch options must be unchanged"


# ------------------------------------------------------------------------------------------------ B. pipeline env
HF = ("HF_HUB_DISABLE_SYMLINKS", "HF_HUB_DISABLE_SYMLINKS_WARNING")


def test_pipeline_env_sets_both_hugging_face_variables_to_one():
    from autoclip import clip

    out = clip.pipeline_env({})
    assert out["HF_HUB_DISABLE_SYMLINKS"] == "1"
    assert out["HF_HUB_DISABLE_SYMLINKS_WARNING"] == "1"


def test_pipeline_env_keeps_every_other_key_untouched():
    from autoclip import clip

    base = {"PATH": "/usr/bin", "HOME": "/home/x", "PUBLIKCLIP_WORKTREE": "/w", "EMPTY": ""}
    out = clip.pipeline_env(base)
    for k, v in base.items():
        assert out[k] == v
    assert set(out) == set(base) | set(HF)


def test_pipeline_env_overrides_a_different_existing_value():
    from autoclip import clip

    out = clip.pipeline_env({"HF_HUB_DISABLE_SYMLINKS": "0", "HF_HUB_DISABLE_SYMLINKS_WARNING": "0", "KEEP": "a"})
    assert out["HF_HUB_DISABLE_SYMLINKS"] == "1" and out["HF_HUB_DISABLE_SYMLINKS_WARNING"] == "1"
    assert out["KEEP"] == "a"


def test_pipeline_env_does_not_mutate_its_input():
    from autoclip import clip

    base = {"PATH": "/usr/bin"}
    snapshot = dict(base)
    out = clip.pipeline_env(base)
    assert base == snapshot and "HF_HUB_DISABLE_SYMLINKS" not in base
    assert out is not base
    out["PATH"] = "changed"
    out["EXTRA"] = "1"
    assert base == snapshot, "result shares state with the input"


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_pipeline_env_is_the_same_on_every_platform(monkeypatch, platform):
    from autoclip import clip

    monkeypatch.setattr(sys, "platform", platform)
    out = clip.pipeline_env({"X": "y"})
    assert out == {"X": "y", "HF_HUB_DISABLE_SYMLINKS": "1", "HF_HUB_DISABLE_SYMLINKS_WARNING": "1"}


def test_the_clip_stage_starts_publikclip_with_the_variables_in_the_child_env(make_env, monkeypatch, tmp_path):
    """Through the public clip.run: the child process gets the Hugging Face variables and the rest of the env."""
    from autoclip import clip
    from autoclip.types import Source

    env = make_env()
    wt = tmp_path / "publikclip-worktree"
    (wt / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(wt))
    monkeypatch.setenv("IGFIX_SENTINEL", "keep-me")
    monkeypatch.delenv("HF_HUB_DISABLE_SYMLINKS", raising=False)
    monkeypatch.delenv("HF_HUB_DISABLE_SYMLINKS_WARNING", raising=False)
    seen: list[dict] = []

    class FakeProc:
        stdout = iter(())

        def wait(self, timeout=None):
            return 1

        def kill(self):
            pass

    def fake_popen(cmd, *a, **kw):
        seen.append({"cmd": cmd, "env": kw.get("env")})
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    src = Source(campaign_id="cr-1", path=str(tmp_path / "src.mp4"), sha256="igfix-sha")
    with pytest.raises(Exception):
        clip.run(env.conn, env.cfg, src, make_campaign())
    assert seen, "the pipeline child was never started"
    child_env = seen[0]["env"]
    assert child_env is not None, "child started without an explicit env, so the variables cannot be set"
    assert child_env.get("HF_HUB_DISABLE_SYMLINKS") == "1"
    assert child_env.get("HF_HUB_DISABLE_SYMLINKS_WARNING") == "1"
    assert child_env.get("IGFIX_SENTINEL") == "keep-me"
    import os

    assert "HF_HUB_DISABLE_SYMLINKS" not in os.environ, "the parent process env must stay untouched"


def test_a_different_signed_in_account_refuses_and_shares_nothing(env, ig):
    """PS2: when Instagram home shows a different signed-in account, stop before create and share nothing."""
    site = Site(collapsed("a"), handle=OTHER_HANDLE)
    result = ig(site)

    assert result.status == "failed_safe", f"status={result.status!r} error={result.error!r}"
    err = str(getattr(result, "error", "") or "")
    assert err.startswith("Instagram identity:"), f"expected identity refusal, got {err!r}"
    assert site.first("create_click") is None, f"must not click create for another account: {site.events}"
    assert site.first("selected") is None, f"must not select a video for another account: {site.events}"
    assert site.first("configure") is None, f"must not share for another account: {site.events}"
    assert site.configure_calls == [], f"must not call configure for another account: {site.configure_calls}"
    assert not result.post_url
    assert env.rows("SELECT status FROM posts WHERE status IN ('published', 'unknown')") == []
