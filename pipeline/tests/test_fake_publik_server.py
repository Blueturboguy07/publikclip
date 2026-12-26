"""Self-tests for FakePublikServer so every response mode is verified fast."""

from __future__ import annotations

import httpx
import pytest

from fake_publik_server import FakePublikConfig, FakePublikServer, SAMPLE_BRIEF


def test_fake_server_200_and_idempotency():
    with FakePublikServer(FakePublikConfig(mode="ok_200")) as srv:
        headers = {"Authorization": "Bearer pk_test", "Idempotency-Key": "idem-1"}
        r1 = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, headers=headers, timeout=2.0)
        r2 = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, headers=headers, timeout=2.0)
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]
        assert r1.json()["brief"]["schema"] == "research/1"
        assert len(srv.paid_research_posts()) == 1
        assert len(srv.requests_for("/research", method="POST")) == 2


def test_fake_server_202_polling_steps():
    with FakePublikServer(FakePublikConfig(mode="ok_202")) as srv:
        r = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, timeout=2.0)
        assert r.status_code == 202
        rid = r.json()["id"]
        steps = []
        final = None
        for _ in range(10):
            g = httpx.get(f"{srv.base_url}/research/{rid}", timeout=2.0).json()
            steps.append(g["step"])
            if g["status"] == "done":
                final = g
                break
        assert steps == ["searching", "reading", "writing", "done"]
        assert final is not None and final["brief"] == SAMPLE_BRIEF


@pytest.mark.parametrize("mode,status", [("402", 402), ("404", 404), ("500", 500), ("503", 503)])
def test_fake_server_error_modes(mode: str, status: int):
    with FakePublikServer(FakePublikConfig(mode=mode)) as srv:
        r = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, timeout=2.0)
        assert r.status_code == status
        if status == 402:
            assert r.json()["error"]["top_up_url"].startswith("https://")


def test_fake_server_402_after_hold_and_not_enough_evidence():
    with FakePublikServer(FakePublikConfig(mode="402_after_hold")) as srv:
        r = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, timeout=2.0)
        assert r.status_code == 202
        g = httpx.get(f"{srv.base_url}/research/{r.json()['id']}", timeout=2.0)
        assert g.status_code == 402
        assert g.json()["error"]["top_up_url"].startswith("https://")

    with FakePublikServer(FakePublikConfig(mode="not_enough_evidence")) as srv:
        r = httpx.post(f"{srv.base_url}/research", json={"topic": "study desk"}, timeout=2.0)
        assert r.status_code == 200
        assert r.json()["status"] == "not_enough_evidence"
        assert r.json()["brief"] is None
