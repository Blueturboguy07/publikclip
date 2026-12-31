"""Regression tests for Windows live E2E fixes across ContentRewards, Clipster, and Vyro."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from autoclip import connections, db, marketplace_api, niche, submit
from autoclip.config import Config
from autoclip.submit import sync_vyro, vyro
from autoclip.types import Campaign


class _HydratingFakePage:
    def __init__(self, url: str, ready_after_waits: int, selector_when_ready: str) -> None:
        self.url = url
        self._waits = 0
        self._ready_after = ready_after_waits
        self._selector = selector_when_ready

    def goto(self, url: str, **_kw: Any) -> None:
        self.url = url

    def wait_for_timeout(self, _ms: int) -> None:
        self._waits += 1

    def locator(self, selector: str) -> Any:
        matched = self._waits >= self._ready_after and selector == self._selector

        class _Loc:
            def count(self_inner) -> int:
                return 1 if matched else 0

        return _Loc()


def test_connections_check_waits_for_spa_hydration_and_clipster_signin_button(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path)
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    from contextlib import contextmanager

    @contextmanager
    def fake_vyro_opener(_pdir: Path, **_kw: Any):
        yield object(), _HydratingFakePage("https://app.vyro.com/", 2, 'a[href="/campaigns/add-clips"]')

    @contextmanager
    def fake_clipster_opener(_pdir: Path, **_kw: Any):
        yield object(), _HydratingFakePage("https://www.clipster.com/discover", 2, "button#header-sign-in-button")

    c_vyro = connections.check(conn, cfg, "vyro", opener=fake_vyro_opener)
    assert c_vyro.status == "connected"
    assert c_vyro.detail == "ok"

    c_clipster = connections.check(conn, cfg, "clipster", opener=fake_clipster_opener)
    assert c_clipster.status == "needs_login"
    assert c_clipster.detail == "login_page"
    conn.close()


def test_vyro_oauth_skips_nested_unlinked_status_and_uses_me_endpoints(tmp_path: Path) -> None:
    payload = [
        {
            "id": "unlinked_ig",
            "platform": "instagram",
            "connectionType": "oauth",
            "status": {"id": "unlinked", "timestamp": "2026-12-07T10:29:45Z"},
        },
        {
            "id": "active_yt",
            "platform": "youtube",
            "connectionType": "oauth",
            "status": {"id": "active", "timestamp": "2026-12-01T23:54:48Z"},
        },
    ]
    assert vyro._find_oauth_account(payload, "instagram") is None
    assert vyro._find_oauth_account(payload, "youtube") == "active_yt"

    cfg = Config(home=tmp_path)
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    class _Resp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data
            self.text = ""

        def json(self) -> Any:
            return self._data

    class _Client:
        def post(self, url: str, **_kw: Any) -> _Resp:
            if url.endswith("/auth/refresh"):
                return _Resp(200, {"accessToken": "test-jwt"})
            return _Resp(404, {})

        def get(self, url: str, **_kw: Any) -> _Resp:
            if url.endswith("/clips"):
                return _Resp(404, {"message": "not found"})
            if url.endswith("/clips/me"):
                return _Resp(200, {"data": []})
            if url.endswith("/payouts/balance"):
                return _Resp(404, {"message": "not found"})
            if url.endswith("/payments/balances"):
                return _Resp(200, [{"balance": 12.5, "currency": "usd"}])
            return _Resp(404, {})

    res = sync_vyro.sync_vyro(conn, cfg, client=_Client(), sleep_fn=lambda _s: None)
    assert res["ok"] is True
    assert res["wallet_balance_usd"] == 12.5
    conn.close()


def test_marketplace_sync_uses_sync_contentrewards_and_can_post_clipster(tmp_path: Path, monkeypatch: Any) -> None:
    cfg = Config(home=tmp_path)
    cfg.ensure_dirs()
    conn = db.connect(cfg)

    called = {"cr": False}

    def fake_sync_cr(_conn: Any, _cfg: Any, *, force: bool = False, **_kw: Any) -> dict[str, Any]:
        called["cr"] = force
        return {"ok": True, "submissions_updated": 3}

    monkeypatch.setattr(marketplace_api.sync_cr, "sync_contentrewards", fake_sync_cr)
    out = marketplace_api.sync_marketplaces(conn, cfg, source="contentrewards")
    assert out["ok"] is True
    assert out["sync_results"]["contentrewards"]["ok"] is True
    assert called["cr"] is True

    camp = Campaign(
        id="clipster-1a1429ec-1c70-473e-81a2-f79836f2d6cd",
        source="clipster",
        url="https://www.clipster.com/campaigns/1a1429ec-1c70-473e-81a2-f79836f2d6cd",
        title="Freecash Christmas Express [CLIPPING] 3",
        platforms=["youtube", "instagram", "tiktok"],
        cpm_by_platform={"youtube": 3.0, "instagram": 3.0, "tiktok": 3.0},
        status="joined",
    )
    connections._save(
        conn,
        connections.Connection(marketplace="clipster", profile_dir=str(tmp_path / "p"), status="connected", detail="ok"),
    )

    assert submit.can_submit("clipster") is True
    assert submit.can_post_to_campaign(conn, cfg, camp, "youtube") == (True, "ok")
    assert niche.is_spoken_campaign(Campaign(id="c1", source="contentrewards", url="https://x", title="AI Podcast")) is True
    conn.close()
