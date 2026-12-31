"""Independent blind rule tests for AB1 UTF-8 stdout contract on `autoclip app <verb>`.

Runs the real CLI as a child process (`python -m autoclip --home DIR app VERB`),
reads raw bytes from stdout, decodes as strict UTF-8, parses the single JSON object
line, and verifies exact round-trip readback under PYTHONIOENCODING=cp1252, ascii,
and utf-8.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import config, db
from autoclip.types import Campaign


AUTOCLIP_ROOT = Path(__file__).resolve().parent.parent
IO_ENCODINGS = ("cp1252", "ascii", "utf-8")


@pytest.fixture(autouse=True)
def guards():
    """Child CLI processes require subprocess spawning."""
    yield


def _seed_home(
    base_dir: Path,
    *,
    account_label: str,
    campaign_title: str,
) -> Path:
    home = base_dir / "home"
    home.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "settings": {"llm": "claude"},
        "accounts": [
            {
                "id": "acct_utf8",
                "platform": "youtube",
                "handle": account_label,
                "active": True,
                "posting": False,
            }
        ],
    }
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(yaml_data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    cfg = config.load(home)
    cfg.ensure_dirs()
    conn = db.connect(cfg)
    try:
        db.upsert_campaign(
            conn,
            Campaign(
                id="camp_utf8",
                source="contentrewards",
                url="https://contentrewards.com/c/camp_utf8",
                title=campaign_title,
                cpm_by_platform={"youtube": 3.0},
                brief_text=f"Brief for {campaign_title}",
                status="joined",
                platforms=["youtube"],
            ),
        )
    finally:
        conn.close()
    return home


def _run_app_cli_raw(
    home: Path,
    *app_args: str,
    io_encoding: str,
) -> tuple[bytes, dict[str, Any]]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(AUTOCLIP_ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = io_encoding
    env["PYTHONUTF8"] = "0"
    env.pop("AUTOCLIP_HOME", None)

    proc = subprocess.run(
        [sys.executable, "-m", "autoclip", "--home", str(home), "app", *app_args],
        cwd=str(AUTOCLIP_ROOT),
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert proc.returncode == 0, (
        f"AB1 violated (PYTHONIOENCODING={io_encoding}, args={app_args!r}): "
        f"rc={proc.returncode}, stderr={proc.stderr!r}, stdout={proc.stdout!r}"
    )

    raw = proc.stdout
    try:
        decoded = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        pytest.fail(
            f"AB1 violated (PYTHONIOENCODING={io_encoding}, args={app_args!r}): "
            f"stdout is not valid UTF-8: {exc}; raw={raw!r}"
        )

    lines = decoded.splitlines()
    assert len(lines) == 1, (
        f"AB1 violated (PYTHONIOENCODING={io_encoding}, args={app_args!r}): "
        f"expected exactly 1 JSON line, got {len(lines)}: {decoded!r}"
    )
    payload = json.loads(lines[0])
    assert isinstance(payload, dict), f"Expected JSON object, got {type(payload).__name__}"
    return raw, payload


@pytest.mark.parametrize("io_encoding", IO_ENCODINGS)
@pytest.mark.parametrize(
    "account_label,campaign_title",
    [
        ("José", "Campaña José"),
        ("José 🎬 日本語", "José 🔥 日本語キャンペーン"),
    ],
)
def test_ab1_status_preserves_accents_emoji_and_japanese_as_utf8(
    tmp_path: Path,
    io_encoding: str,
    account_label: str,
    campaign_title: str,
) -> None:
    home = _seed_home(tmp_path, account_label=account_label, campaign_title=campaign_title)
    _, payload = _run_app_cli_raw(home, "status", io_encoding=io_encoding)

    assert payload["ok"] is True, f"status failed under {io_encoding}: {payload!r}"
    accts = payload.get("accounts") or []
    assert any(a.get("handle") == account_label for a in accts), (
        f"Account label {account_label!r} did not round-trip in accounts: {accts!r}"
    )
    camps = (payload.get("desk") or {}).get("campaigns") or []
    assert any(c.get("title") == campaign_title for c in camps), (
        f"Campaign title {campaign_title!r} did not round-trip in desk.campaigns: {camps!r}"
    )


@pytest.mark.parametrize("io_encoding", IO_ENCODINGS)
@pytest.mark.parametrize(
    "app_args,expected_echo",
    [
        (("José 🎬 日本語",), "José 🎬 日本語"),
        (("account-remove", "--id", "José 🎬 日本語"), "José 🎬 日本語"),
    ],
)
def test_ab1_bad_argument_echoed_in_error_as_utf8(
    tmp_path: Path,
    io_encoding: str,
    app_args: tuple[str, ...],
    expected_echo: str,
) -> None:
    home = tmp_path / "err_home"
    home.mkdir()
    _, payload = _run_app_cli_raw(home, *app_args, io_encoding=io_encoding)

    assert payload["ok"] is False
    assert isinstance(payload.get("code"), str) and payload["code"]
    err = payload.get("error")
    assert isinstance(err, str) and expected_echo in err, (
        f"Expected echoed bad argument {expected_echo!r} in error under {io_encoding}, got {payload!r}"
    )


def test_ab1_seeded_property_unicode_roundtrip_across_code_pages(tmp_path: Path) -> None:
    rng = random.Random(20261228)

    accent_pool = ["José", "Renée", "François", "Łódź", "Søren", "Ümit"]
    emoji_pool = ["🎬", "🔥", "🚀", "✨", "🎉", "🎧"]
    script_pool = ["日本語", "動画テスト", "한국어", "العربية", "Ελληνικά", "Привет"]

    # 3 fixed-seed examples (one per code page), each covering both status readback
    # (accent-only label + multi-script/emoji title) and echoed bad-argument error.
    for idx, io_encoding in enumerate(IO_ENCODINGS):
        acc_only = f"{rng.choice(['José', 'Renée', 'François'])} {rng.choice(['José', 'Renée', 'François'])}"
        mixed = f"{rng.choice(accent_pool)} {rng.choice(emoji_pool)} {rng.choice(script_pool)}"
        home = _seed_home(tmp_path / f"ex_{idx}", account_label=acc_only, campaign_title=mixed)

        _, status_payload = _run_app_cli_raw(home, "status", io_encoding=io_encoding)
        assert status_payload["ok"] is True
        accts = status_payload.get("accounts") or []
        camps = (status_payload.get("desk") or {}).get("campaigns") or []
        assert any(a.get("handle") == acc_only for a in accts), (
            f"Example {idx} ({io_encoding}): handle {acc_only!r} did not round-trip: {accts!r}"
        )
        assert any(c.get("title") == mixed for c in camps), (
            f"Example {idx} ({io_encoding}): title {mixed!r} did not round-trip: {camps!r}"
        )

        _, err_payload = _run_app_cli_raw(
            home, "account-remove", "--id", mixed, io_encoding=io_encoding
        )
        assert err_payload["ok"] is False
        assert mixed in (err_payload.get("error") or ""), (
            f"Example {idx} ({io_encoding}): bad arg {mixed!r} not echoed in {err_payload!r}"
        )
