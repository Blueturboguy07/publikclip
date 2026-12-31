"""Real-browser submit intake detection and confirm deadline tests (rules LI3 and LI5).

Uses real headless Chrome via tests/realbrowser.py, fake contentrewards.com served
through Playwright request interception (no network), and the public autoclip.submit.submit
entry point. A capture-phase pointer/click spy records any attempted click on disabled
or enabled controls.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable

import pytest

from autoclip import campaignstatus as cs
from autoclip.submit import window as swin
from loopclock import FakeClock
from test_contentrewards_submit_form import (  # noqa: F401
    CAMPAIGN_URL,
    POST_URL,
    Site,
    clip_json,
    env,
    guards,
    run_submit,
    sub_rows,
)

SCRIPTS_CAMPAIGN_STATUS = True
UTC = timezone.utc
POSTED_AT = datetime(2026, 12, 27, 15, 0, 0, tzinfo=UTC)
OPEN_BUTTON = '<button id="open">Submit clip</button>'

CLICK_SPY_JS = """
<script>
(function() {
  function report(ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest('button, [role="button"]') : null;
    if (!el) return;
    var id = el.id || el.textContent.trim().slice(0, 30);
    var dis = el.disabled || el.getAttribute('aria-disabled') === 'true' ? 'disabled' : 'enabled';
    fetch('/__t/btn_' + ev.type + '?d=' + encodeURIComponent(id + ':' + dis) + '&t=' + Date.now()).catch(function(){});
  }
  document.addEventListener('pointerdown', report, true);
  document.addEventListener('click', report, true);
})();
</script>
"""


class IntakeSite(Site):
    """Fake Content Rewards campaign page with configurable entry/confirm state and click tracing."""

    def __init__(
        self,
        *,
        lines: tuple[str, ...] = (),
        button: str = "enabled",
        close_while_open: str | None = None,
        draft_form: bool = False,
        on_event: Callable[[str, str], None] | None = None,
        **kw,
    ) -> None:
        super().__init__(**kw)
        self.lines = lines
        self.button = button
        self.close_while_open = close_while_open
        self.draft_form = draft_form
        self.on_event = on_event

    def html(self) -> str:
        html = super().html()
        if self.button == "disabled":
            assert OPEN_BUTTON in html
            html = html.replace(OPEN_BUTTON, '<button id="open" disabled>Submit clip</button>')
        elif self.button == "absent":
            assert OPEN_BUTTON in html
            html = html.replace(OPEN_BUTTON, "")

        extra_parts: list[str] = []
        if self.lines:
            extra_parts.append(
                "<section class='intake-status'>"
                + "".join(f"<p>{line}</p>" for line in self.lines)
                + "</section>"
            )
        if self.draft_form:
            extra_parts.append(
                "<section class='draft-gate'><h2>Submit a draft</h2>"
                "<input type='file' id='draft-file'></section>"
            )
        if self.close_while_open:
            msg = self.close_while_open.replace("'", "\\'")
            extra_parts.append(
                "<script>"
                "(function(){"
                "  var inp = document.getElementById('link');"
                "  if (inp) {"
                "    inp.addEventListener('input', function(){"
                "      var btn = document.getElementById('send');"
                "      if (btn) { btn.disabled = true; btn.setAttribute('aria-disabled', 'true'); }"
                "      if (!document.getElementById('mid-close-banner')) {"
                "        var p = document.createElement('p');"
                "        p.id = 'mid-close-banner';"
                "        p.textContent = '" + msg + "';"
                "        document.body.insertBefore(p, document.body.firstChild);"
                "      }"
                "    });"
                "  }"
                "})();"
                "</script>"
            )
        extra_parts.append(CLICK_SPY_JS)
        return html.replace("</body>", "".join(extra_parts) + "</body>")

    def _route(self, route) -> None:
        before = len(self.events)
        super()._route(route)
        if self.on_event and len(self.events) > before:
            kind, detail, _t = self.events[-1]
            self.on_event(kind, detail)

    def clicked_buttons(self) -> list[str]:
        return [d for k, d, _t in self.events if k in ("btn_pointerdown", "btn_click")]

    def disabled_clicks(self) -> list[str]:
        dis = [d for d in self.clicked_buttons() if d.endswith(":disabled")]
        dis += [k for k, _d, _t in self.events if k == "press_while_disabled"]
        return dis

    def confirm_clicks(self) -> list[str]:
        out = [d for k, d, _t in self.events if k == "press"]
        out += [
            d
            for k, d, _t in self.events
            if k in ("btn_pointerdown", "btn_click") and d.startswith("send:")
        ]
        return out


def seed_post(env, public, posted_at: datetime, key: str) -> int:
    public.result = True
    pid = env.seed.post(
        "ig1",
        posted_at,
        key=key,
        post_url=POST_URL,
        post_id="LI3POST1",
        verified_public=1,
        short_confirmed=1,
    )
    env.conn.execute(
        "UPDATE clips SET json=? WHERE id=(SELECT clip_id FROM posts WHERE id=?)",
        (clip_json(22.0), pid),
    )
    env.conn.commit()
    return pid


def failure_snapshot(env) -> dict:
    return {
        "kv": env.rows(
            "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' "
            "OR key LIKE 'cooldown:%' OR key LIKE 'fail:%' ORDER BY key"
        ),
        "fix_signatures": env.rows("SELECT sig FROM fix_signatures"),
    }


# ============================================================================
# LI3: Stopped intake recognition with zero clicks on disabled/confirm controls
# ============================================================================
LI3_PHRASINGS = [
    "Not accepting submissions",
    "not accepting clips",
    "NOT ACCEPTING POSTS",
    "Currently not accepting submissions",
    "Status: Currently not accepting clips",
    "Joined \u00b7 Currently not accepting posts",
    "No longer accepting submissions",
    "This campaign is no longer accepting clips",
    "Campaign no longer accepting posts",
    "Submissions closed",
    "Status: Submissions closed",
    "Campaign paused",
    "Out of budget",
    "This campaign was refunded by the brand",
    "Refunded",
    "Budget refunded",
]


@pytest.mark.parametrize("button", ["disabled", "absent"])
@pytest.mark.parametrize("line", LI3_PHRASINGS)
def test_LI3_stopped_intake_returns_campaign_not_accepting_with_zero_clicks(
    env, public, monkeypatch, run_submit, button: str, line: str
):
    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key=f"li3-{button}-{abs(hash(line)) % 100000}")
    before = failure_snapshot(env)
    site = IntakeSite(lines=(line,), button=button)

    res, _calls = run_submit(site, pid)

    assert res.status == swin.INTAKE_WAIT, f"expected {swin.INTAKE_WAIT}, got {res}"
    assert res.marketplace_ref, f"expected visible reason in marketplace_ref: {res}"
    assert site.disabled_clicks() == [], f"disabled button must never be clicked: {site.disabled_clicks()}"
    assert site.confirm_clicks() == [], f"confirm button must never be clicked: {site.confirm_clicks()}"
    assert site.posts == [], f"no submission POST may be sent when intake is closed: {site.posts}"
    assert sub_rows(env, pid) == [], f"closure inside window must write no final submission row: {sub_rows(env, pid)}"
    latest = cs.latest(env.conn, "cr-1")
    assert latest is not None and latest.accepting is False
    assert failure_snapshot(env) == before


def test_LI3_confirm_control_becoming_disabled_while_form_open_is_recognized_without_clicking(
    env, public, monkeypatch, run_submit
):
    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key="li3-mid-form-close")
    before = failure_snapshot(env)
    site = IntakeSite(
        button="enabled",
        lock="none",
        close_while_open="Status: Currently not accepting submissions",
    )

    res, _calls = run_submit(site, pid)

    assert res.status == swin.INTAKE_WAIT, res
    assert "not accepting" in str(res.marketplace_ref or "").lower(), res
    assert site.disabled_clicks() == [], f"disabled confirm control received a click: {site.disabled_clicks()}"
    assert site.posts == [], f"no API submission POST may be sent: {site.posts}"
    assert sub_rows(env, pid) == [], f"no final submission row may be written: {sub_rows(env, pid)}"
    assert failure_snapshot(env) == before


def test_LI3_disabled_entry_without_recognized_reason_still_receives_no_click(
    env, public, monkeypatch, run_submit
):
    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key="li3-disabled-no-reason")
    site = IntakeSite(lines=("Welcome to the creator dashboard.",), button="disabled")

    res, _calls = run_submit(site, pid)

    assert res.status != "submitted", res
    assert site.disabled_clicks() == [], f"disabled control must never be clicked: {site.disabled_clicks()}"
    assert site.posts == []


def test_LI3_open_campaign_whose_brief_mentions_pauses_budgets_and_refunds_submits(
    env, public, monkeypatch, run_submit
):
    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key="li3-open-noisy-brief")
    site = IntakeSite(
        lines=(
            "FAQ: Campaigns may pause when out of budget.",
            "Unused funds are refunded when a campaign ends.",
            "Note: clips are not accepted after a campaign stops accepting submissions.",
        ),
        button="enabled",
    )

    res, _calls = run_submit(site, pid)

    assert res.status == "submitted", res
    assert len(site.posts) == 1
    assert sub_rows(env, pid)[0][0] == "submitted"


def test_LI3_draft_upload_requirement_keeps_immediate_final_refusal(
    env, public, monkeypatch, run_submit
):
    from test_draft_approval import DraftSite

    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key="li3-draft-final")
    site = DraftSite(variant="modal")

    res, _calls = run_submit(site, pid)

    assert res.status == "expired", f"draft-upload requirement must keep final expired refusal: {res}"
    rows = sub_rows(env, pid)
    assert len(rows) == 1 and rows[0][0] == "expired"
    assert site.posts == []


# ============================================================================
# LI5: Confirm deadline (29m59s, 30m00s, 30m01s, crossed after opening form)
#      and suppression by existing submitted/unknown/expired rows
# ============================================================================
@pytest.mark.parametrize("elapsed_s, expect_submit", [(29 * 60 + 59, True), (30 * 60, True), (30 * 60 + 1, False)])
def test_LI5_confirm_deadline_boundaries_29m59s_30m00s_30m01s(
    env, public, monkeypatch, run_submit, elapsed_s: int, expect_submit: bool
):
    FakeClock(POSTED_AT + timedelta(seconds=elapsed_s)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key=f"li5-bound-{elapsed_s}")
    site = IntakeSite(button="enabled")

    res, _calls = run_submit(site, pid)

    if expect_submit:
        assert res.status == "submitted", f"elapsed={elapsed_s}s should submit: {res}"
        assert len(site.posts) == 1
    else:
        assert res.status == "expired", f"elapsed={elapsed_s}s should expire: {res}"
        assert site.posts == [], "must not submit past p + 30 minutes"
        assert site.confirm_clicks() == []


def test_LI5_deadline_crossed_after_opening_campaign_and_preparing_form_blocks_confirm(
    env, public, monkeypatch, run_submit
):
    clock = FakeClock(POSTED_AT + timedelta(minutes=29, seconds=55)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key="li5-cross-in-form")
    advanced = {"done": False}

    def advance_past_deadline(kind: str, _detail: str) -> None:
        if not advanced["done"] and kind == "link_filled":
            advanced["done"] = True
            clock.set(POSTED_AT + timedelta(minutes=30, seconds=1))

    site = IntakeSite(button="enabled", on_event=advance_past_deadline)

    res, _calls = run_submit(site, pid)

    assert advanced["done"], f"control: test must reach link_filled before advancing clock; events={site.events}"
    assert res.status == "expired", f"deadline crossed before Confirm must expire without confirming: {res}"
    assert site.confirm_clicks() == [], f"confirm must not be clicked after p + 30m: {site.confirm_clicks()}"
    assert site.posts == [], f"no API submission POST allowed after p + 30m: {site.posts}"
    rows = sub_rows(env, pid)
    assert len(rows) == 1 and rows[0][0] == "expired"


@pytest.mark.parametrize("existing_status", ["submitted", "unknown", "expired"])
def test_LI5_existing_terminal_or_unknown_submission_row_suppresses_another_confirm(
    env, public, monkeypatch, run_submit, existing_status: str
):
    FakeClock(POSTED_AT + timedelta(minutes=5)).install(monkeypatch)
    pid = seed_post(env, public, POSTED_AT, key=f"li5-existing-{existing_status}")
    env.seed.submission(pid, "cr-1", status=existing_status, ref=f"prior-{existing_status}")
    site = IntakeSite(button="enabled")

    res, _calls = run_submit(site, pid)

    assert res.status == existing_status, res
    assert site.posts == [], f"existing {existing_status} row must suppress another submit POST"
    assert site.confirm_clicks() == []
    assert sub_rows(env, pid) == [(existing_status, f"prior-{existing_status}")]
