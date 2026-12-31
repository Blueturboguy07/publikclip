"""Phase 3B mutant-killer behavioral tests for autoclip.config and autoclip.clip.

Targets:
  - autoclip.config: _append_jsonl_line, log_event
  - autoclip.clip:   _clean_source_url, resolve_target_accounts, resolve_allowed_sources,
                     format_clip_context_block, build_options, write_evidence
"""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows does not ship POSIX fcntl
    fcntl = None  # type: ignore[assignment]
import json
import os
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from autoclip import clip as clipmod
from autoclip import config as cfgmod
from autoclip import db as dbmod
from autoclip import notify as notifymod
from autoclip.config import Account, Config, _WIN_LOG_LOCK_OFFSET, _append_jsonl_line, log_event
from autoclip.research.allowed import AllowedEntry
from autoclip.types import Campaign, ClipRecord, Source


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_cfg(tmp_path: Path, accounts: list[Account] | None = None, *, settings: dict[str, Any] | None = None) -> Config:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return Config(
        home=home,
        data_dir=home,
        publikclip_repo=tmp_path / "publikclip",
        accounts=list(accounts or []),
        settings=dict(settings or {}),
    )


def _make_acct(
    tmp_path: Path,
    aid: str,
    *,
    platform: str = "instagram",
    niche: str = "",
    handle: str = "",
    active: bool = True,
    only_campaigns: tuple[str, ...] = (),
) -> Account:
    return Account(
        id=aid,
        platform=platform,
        profile_dir=tmp_path / "profiles" / (aid or "anon"),
        niche=niche,
        handle=handle,
        active=active,
        only_campaigns=only_campaigns,
    )


def _make_campaign(
    cid: str = "camp-1",
    *,
    title: str = "General Clipping Campaign",
    kind: str = "clipping",
    platforms: list[str] | None = None,
    brief_text: str = "",
    source_footage_urls: list[str] | None = None,
    required_mentions: list[str] | None = None,
    min_length_s: float | None = None,
    max_length_s: float | None = None,
    score_factors: dict[str, Any] | None = None,
) -> Campaign:
    return Campaign(
        id=cid,
        source="contentrewards",
        url=f"https://example.com/campaigns/{cid}",
        title=title,
        kind=kind,
        platforms=list(platforms) if platforms is not None else ["instagram", "youtube"],
        brief_text=brief_text,
        source_footage_urls=list(source_footage_urls or []),
        required_mentions=list(required_mentions or []),
        min_length_s=min_length_s,
        max_length_s=max_length_s,
        score_factors=dict(score_factors or {}),
    )


# ===========================================================================
# TARGET 1A: autoclip.config._append_jsonl_line
# ===========================================================================

class TestAppendJsonlLineMutantKillers:
    def test_one_byte_at_a_time_os_write_succeeds_cleanly(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Kills `if written <= 1:` mutant: 1-byte partial writes MUST advance the view cleanly."""
        target = tmp_path / "one_byte.jsonl"
        payload = b'{"stage":"clip","msg":"single-byte-write-test"}\n'
        real_write = os.write
        write_sizes: list[int] = []

        def write_one_byte(fd: int, data: Any) -> int:
            chunk = bytes(data)[:1]
            n = real_write(fd, chunk)
            write_sizes.append(n)
            return n

        monkeypatch.setattr(cfgmod.os, "write", write_one_byte)
        _append_jsonl_line(target, payload)

        assert target.read_bytes() == payload
        assert len(write_sizes) == len(payload)
        assert all(sz == 1 for sz in write_sizes)

    def test_zero_byte_os_write_raises_exact_short_write_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills exact OSError message mutation on short write."""
        target = tmp_path / "zero_write.jsonl"
        monkeypatch.setattr(cfgmod.os, "write", lambda fd, data: 0)
        with pytest.raises(OSError) as exc_info:
            _append_jsonl_line(target, b'{"x":1}\n')
        assert str(exc_info.value) == "short write to jsonl log"

    @pytest.mark.skipif(fcntl is None, reason="POSIX fcntl not available on Windows")
    def test_posix_flock_acquires_lock_ex_and_releases_lock_un_with_exact_fd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills `locked = False` / `locked = None` skipping unlock, plus os.open flags/mode mutations."""
        target = tmp_path / "flock_spy.jsonl"
        payload = b'{"event":"flock_check"}\n'
        real_open = os.open
        real_flock = fcntl.flock

        open_calls: list[tuple[Path, int, int | None]] = []
        flock_calls: list[tuple[int, int]] = []
        opened_fds: list[int] = []

        def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            mode = args[0] if args else kwargs.get("mode")
            open_calls.append((Path(path), flags, mode))
            fd = real_open(path, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def spy_flock(fd: int, op: int) -> None:
            flock_calls.append((fd, op))
            real_flock(fd, op)

        with monkeypatch.context() as mp:
            mp.setattr(cfgmod.os, "open", spy_open)
            mp.setattr(fcntl, "flock", spy_flock)
            _append_jsonl_line(target, payload)

        assert target.read_bytes() == payload
        assert len(opened_fds) == 1
        fd = opened_fds[0]
        assert isinstance(fd, int)

        expected_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        assert open_calls == [(target, expected_flags, 0o666)]
        assert flock_calls == [(fd, fcntl.LOCK_EX), (fd, fcntl.LOCK_UN)]

    @pytest.mark.skipif(fcntl is None, reason="POSIX fcntl not available on Windows")
    def test_posix_flock_does_not_unlock_if_lock_ex_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills initial `locked = True` mutation: if LOCK_EX raises, LOCK_UN must NOT be called."""
        target = tmp_path / "flock_fail.jsonl"
        flock_ops: list[int] = []

        def fail_on_lock_ex(fd: int, op: int) -> None:
            flock_ops.append(op)
            if op == fcntl.LOCK_EX:
                raise OSError("lock busy")

        monkeypatch.setattr(fcntl, "flock", fail_on_lock_ex)
        with pytest.raises(OSError, match="lock busy"):
            _append_jsonl_line(target, b'{"x":1}\n')
        assert flock_ops == [fcntl.LOCK_EX]

    def test_o_binary_flag_ored_when_present_on_os(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills getattr(os, 'O_BINARY', 0) mutations (wrong object / wrong attr name / wrong default)."""
        target = tmp_path / "binary_flag.jsonl"
        real_open = os.open
        real_o_binary = getattr(os, "O_BINARY", 0)
        seen_flags: list[int] = []
        sentinel_binary = 1 << 24  # synthetic bit not conflicting with POSIX flags

        def spy_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
            seen_flags.append(flags)
            return real_open(path, (flags & ~sentinel_binary) | real_o_binary, mode, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(cfgmod.os, "O_BINARY", sentinel_binary, raising=False)
            mp.setattr(cfgmod.os, "open", spy_open)
            _append_jsonl_line(target, b'{"bin":true}\n')

        assert len(seen_flags) == 1
        assert (seen_flags[0] & sentinel_binary) == sentinel_binary
        assert target.read_bytes() == b'{"bin":true}\n'

    def test_windows_msvcrt_locking_and_lseek_receive_exact_non_none_fd_and_seek_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills Windows path fd=None mutations in os.lseek and msvcrt.locking + SEEK_END ordering."""
        target = tmp_path / "win_lock.jsonl"
        payload = b'{"platform":"win32"}\n'

        real_open = os.open
        real_write = os.write

        opened_fds: list[int] = []
        events: list[tuple[Any, ...]] = []

        def spy_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, **kwargs)
            opened_fds.append(fd)
            return fd

        def spy_lseek(fd: int, pos: int, how: int) -> int:
            assert isinstance(fd, int) and fd is not None
            events.append(("lseek", fd, pos, how))
            return 0

        def spy_write(fd: int, data: Any) -> int:
            events.append(("write", fd, bytes(data)))
            return real_write(fd, data)

        def spy_locking(fd: int, mode: int, nbytes: int) -> None:
            assert isinstance(fd, int) and fd is not None
            events.append(("locking", fd, mode, nbytes))

        fake_msvcrt = types.SimpleNamespace(LK_LOCK=101, LK_UNLCK=202, locking=spy_locking)

        with monkeypatch.context() as mp:
            mp.setattr(cfgmod.os, "name", "nt")
            mp.setitem(sys.modules, "msvcrt", fake_msvcrt)
            mp.setattr(cfgmod.os, "open", spy_open)
            mp.setattr(cfgmod.os, "lseek", spy_lseek)
            mp.setattr(cfgmod.os, "write", spy_write)
            _append_jsonl_line(target, payload)

        assert target.read_bytes() == payload
        assert len(opened_fds) == 1
        fd = opened_fds[0]

        assert events == [
            ("lseek", fd, _WIN_LOG_LOCK_OFFSET, os.SEEK_SET),
            ("locking", fd, fake_msvcrt.LK_LOCK, 1),
            ("lseek", fd, 0, os.SEEK_END),
            ("write", fd, payload),
            ("lseek", fd, _WIN_LOG_LOCK_OFFSET, os.SEEK_SET),
            ("locking", fd, fake_msvcrt.LK_UNLCK, 1),
        ]

    def test_windows_msvcrt_no_unlock_if_lk_lock_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If msvcrt.locking(LK_LOCK) fails, LK_UNLCK must not run."""
        target = tmp_path / "win_lock_fail.jsonl"
        lock_modes: list[int] = []

        def failing_locking(fd: int, mode: int, nbytes: int) -> None:
            lock_modes.append(mode)
            if mode == 101:
                raise OSError("windows lock denied")

        fake_msvcrt = types.SimpleNamespace(LK_LOCK=101, LK_UNLCK=202, locking=failing_locking)

        monkeypatch.setattr(cfgmod.os, "name", "nt")
        monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
        monkeypatch.setattr(cfgmod.os, "lseek", lambda fd, pos, how: 0)

        with pytest.raises(OSError, match="windows lock denied"):
            _append_jsonl_line(target, b'{"x":1}\n')
        assert lock_modes == [101]


# ===========================================================================
# TARGET 1B: autoclip.config.log_event
# ===========================================================================

class TestLogEventMutantKillers:
    def test_log_event_defaults_and_exact_core_keys(self, tmp_path: Path) -> None:
        """Kills default arg mutations (level='info', msg='') and exact 'ts' key mutations."""
        cfg = _make_cfg(tmp_path)
        log_event(cfg, "clip")

        log_file = cfg.logs_dir / "clip.jsonl"
        raw_lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 1
        rec = json.loads(raw_lines[0])
        assert set(rec.keys()) == {"ts", "stage", "level", "msg"}
        assert isinstance(rec["ts"], str) and "T" in rec["ts"]
        assert rec["stage"] == "clip"
        assert rec["level"] == "info"
        assert rec["msg"] == ""

    def test_log_event_serializes_path_and_datetime_via_default_str(self, tmp_path: Path) -> None:
        """Kills `default=None` / missing `default=str` mutants on non-JSON native types."""
        cfg = _make_cfg(tmp_path)
        dt = datetime(2026, 12, 20, 15, 30, 0, tzinfo=timezone.utc)
        p = Path("/tmp/x")

        log_event(cfg, "fetch", "warn", "non-json payload", artifact=p, when=dt)

        log_file = cfg.logs_dir / "fetch.jsonl"
        rec = json.loads(log_file.read_text(encoding="utf-8").strip())
        assert set(rec.keys()) == {"ts", "stage", "level", "msg", "artifact", "when"}
        assert rec["stage"] == "fetch"
        assert rec["level"] == "warn"
        assert rec["msg"] == "non-json payload"
        assert rec["artifact"] == str(p)
        assert rec["when"] == str(dt)

    def test_log_event_creates_nonexistent_nested_logs_dir(self, tmp_path: Path) -> None:
        """Kills `parents=False` / `parents=None` / omitted `parents=True` on logs_dir.mkdir."""
        nested_home = tmp_path / "does" / "not" / "exist" / "yet"
        cfg = Config(
            home=nested_home,
            data_dir=nested_home,
            publikclip_repo=tmp_path / "publikclip",
            accounts=[],
            settings={},
        )
        assert not nested_home.exists()
        assert not cfg.logs_dir.exists()

        log_event(cfg, "scout", "info", "created nested parents")

        log_file = cfg.logs_dir / "scout.jsonl"
        assert log_file.is_file()
        rec = json.loads(log_file.read_text(encoding="utf-8").strip())
        assert rec["stage"] == "scout"
        assert rec["msg"] == "created nested parents"

    def test_log_event_notify_owner_invokes_hook_with_exact_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills all 11 notify_owner / owner_event argument mutants."""
        cfg = _make_cfg(tmp_path)
        calls: list[tuple[Any, ...]] = []

        def spy_owner_event(c: Any, stage: Any, msg: Any, fields: Any) -> None:
            calls.append((c, stage, msg, dict(fields) if isinstance(fields, dict) else fields))

        monkeypatch.setattr(notifymod, "owner_event", spy_owner_event)

        log_event(cfg, "post", "error", "captcha challenge", notify_owner=True, account="ig_main")
        assert len(calls) == 1
        c_arg, stage_arg, msg_arg, fields_arg = calls[0]
        assert c_arg is cfg
        assert stage_arg == "post"
        assert msg_arg == "captcha challenge"
        assert fields_arg == {"notify_owner": True, "account": "ig_main"}

        # False notify_owner must NOT trigger hook
        log_event(cfg, "post", "info", "routine ok", notify_owner=False, account="ig_main")
        assert len(calls) == 1


# ===========================================================================
# TARGET 2A: autoclip.clip._clean_source_url
# ===========================================================================

class TestCleanSourceUrlMutantKillers:
    def test_empty_none_and_whitespace_return_empty_string(self) -> None:
        assert clipmod._clean_source_url("") == ""
        assert clipmod._clean_source_url("   \t\n  ") == ""
        assert clipmod._clean_source_url(None) == ""  # type: ignore[arg-type]

    def test_non_youtube_strips_all_query_params_and_fragment(self) -> None:
        """Kills `'youtu.be' not in host`, `keep_query='XXXX'`, `fragment='XXXX'`."""
        cleaned = clipmod._clean_source_url("https://example.com/watch?v=secret&list=priv&token=abc#frag")
        assert cleaned == "https://example.com/watch"
        assert clipmod._clean_source_url("https://cdn.example.org/clip.mp4#t=10") == "https://cdn.example.org/clip.mp4"

    def test_youtu_be_preserves_v_and_list_and_strips_tracking_and_fragment(self) -> None:
        cleaned = clipmod._clean_source_url("https://youtu.be/abc123?v=keep&list=PL1&si=track#t=5")
        assert cleaned == "https://youtu.be/abc123?v=keep&list=PL1"

        upper = clipmod._clean_source_url("https://YOUTU.BE/abc123?v=keep&si=track#frag")
        assert upper == "https://YOUTU.BE/abc123?v=keep"

    def test_youtube_com_preserves_v_and_list_only(self) -> None:
        cleaned = clipmod._clean_source_url("https://www.youtube.com/watch?v=vid99&list=PL99&pp=tracker#t=30")
        assert cleaned == "https://www.youtube.com/watch?v=vid99&list=PL99"

    def test_missing_scheme_or_missing_netloc_falls_back_to_first_question_split(self) -> None:
        """Kills `not parsed.scheme and not parsed.netloc` and `split('?', 1)[0]` mutations."""
        # Has scheme, missing netloc -> must strip query at FIRST '?'
        assert clipmod._clean_source_url("mailto:creator@example.com?subject=hi?extra=2") == "mailto:creator@example.com"
        assert clipmod._clean_source_url("mailto:creator@example.com#section") == "mailto:creator@example.com#section"
        # Missing scheme, has netloc -> must strip query at FIRST '?'
        assert clipmod._clean_source_url("//example.com/path?a=1?b=2") == "//example.com/path"
        # Missing both scheme and netloc -> must strip query at FIRST '?'
        assert clipmod._clean_source_url("relative/video.mp4?token=1?sig=2") == "relative/video.mp4"

    def test_malformed_ipv6_url_value_error_falls_back_to_first_question_split(self) -> None:
        """Kills all `except ValueError: return raw.split('?', 1)[0]` mutations."""
        bad = "http://[bad::ipv6?a=1?b=2"
        assert clipmod._clean_source_url(bad) == "http://[bad::ipv6"


# ===========================================================================
# TARGET 2B: autoclip.clip.resolve_target_accounts
# ===========================================================================

class TestResolveTargetAccountsMutantKillers:
    def test_lane_accounts_match_returns_only_matching_niche_accounts(self, tmp_path: Path) -> None:
        """Kills `if matched:` overwriting matched with unfiltered pool."""
        gaming_acct = _make_acct(tmp_path, "g1", platform="instagram", niche="gaming and esports", handle="gamer1")
        music_acct = _make_acct(tmp_path, "m1", platform="instagram", niche="music and podcasts", handle="music1")
        cfg = _make_cfg(tmp_path, [gaming_acct, music_acct])
        gaming_camp = _make_campaign(
            "camp-game",
            title="Valorant Esports Tournament Highlights",
            platforms=["instagram"],
            brief_text="Clip best gaming esports gameplay clutches",
        )

        result = clipmod.resolve_target_accounts(cfg, gaming_camp)
        assert [a.id for a in result] == ["g1"]

    def test_fallback_when_lane_accounts_empty_filters_by_platform_and_only_campaigns(self, tmp_path: Path) -> None:
        """Kills platform-lowercasing, `or` vs `and`, and `account_allows_campaign` mutations in fallback."""
        # Gaming campaign, but pool only has music accounts -> lane_accounts returns []
        m_ok = _make_acct(
            tmp_path, "m_ok", platform="instagram", niche="music live", only_campaigns=("camp-game",)
        )
        m_wrong_plat = _make_acct(
            tmp_path, "m_wrong_plat", platform="tiktok", niche="music live", only_campaigns=("camp-game",)
        )
        m_wrong_camp = _make_acct(
            tmp_path, "m_wrong_camp", platform="instagram", niche="music live", only_campaigns=("other-camp",)
        )
        cfg = _make_cfg(tmp_path, [m_ok, m_wrong_plat, m_wrong_camp])
        gaming_camp = _make_campaign(
            "camp-game",
            title="Valorant Esports Gameplay",
            platforms=["INSTAGRAM"],  # uppercase to kill `.upper()` mutation
            brief_text="Gaming tournament highlights",
        )

        result = clipmod.resolve_target_accounts(cfg, gaming_camp)
        assert [a.id for a in result] == ["m_ok"]

    def test_fallback_with_empty_campaign_platforms_keeps_allowed_accounts(self, tmp_path: Path) -> None:
        """Kills `(not plats and a.platform in plats)` and `(plats or ...)` when campaign.platforms is empty."""
        m_ok = _make_acct(tmp_path, "m_ok", platform="youtube", niche="music live", only_campaigns=("camp-game",))
        m_blocked = _make_acct(tmp_path, "m_blocked", platform="youtube", niche="music live", only_campaigns=("other",))
        cfg = _make_cfg(tmp_path, [m_ok, m_blocked])
        gaming_camp = _make_campaign(
            "camp-game",
            title="Valorant Esports Gameplay",
            platforms=[],
            brief_text="Gaming tournament highlights",
        )

        result = clipmod.resolve_target_accounts(cfg, gaming_camp)
        assert [a.id for a in result] == ["m_ok"]

    def test_explicit_target_accounts_filters_inactive_and_defaults_missing_active_to_true(
        self, tmp_path: Path
    ) -> None:
        """Kills `getattr(a, 'active', True)` mutations (False/None/missing default/wrong attr)."""
        inactive = _make_acct(tmp_path, "dead", platform="instagram", niche="gaming", active=False)
        duck_no_active = SimpleNamespace(
            id="duck1", platform="instagram", niche="gaming", handle="duckh", only_campaigns=()
        )
        cfg = _make_cfg(tmp_path, [])
        camp = _make_campaign("c1", title="Valorant Gaming Clips", platforms=["instagram"])

        result = clipmod.resolve_target_accounts(cfg, camp, target_accounts=[inactive, duck_no_active])
        assert [a.id for a in result] == ["duck1"]

    def test_deduplicates_accounts_and_drops_empty_or_missing_id_without_breaking(self, tmp_path: Path) -> None:
        """Kills `not aid and aid in seen`, `seen.add(None)`, `break` vs `continue`, and `getattr(id)` mutants."""
        empty_id = _make_acct(tmp_path, "", platform="instagram", niche="gaming")
        no_id_attr = SimpleNamespace(platform="instagram", niche="gaming", active=True, only_campaigns=())
        a1_first = _make_acct(tmp_path, "a1", platform="instagram", niche="gaming", handle="first")
        a1_dup = _make_acct(tmp_path, "a1", platform="instagram", niche="gaming", handle="dup")
        a2_after = _make_acct(tmp_path, "a2", platform="instagram", niche="gaming", handle="second")

        cfg = _make_cfg(tmp_path, [])
        camp = _make_campaign("c1", title="Valorant Gaming Clips", platforms=["instagram"])

        result = clipmod.resolve_target_accounts(
            cfg, camp, target_accounts=[empty_id, no_id_attr, a1_first, a1_dup, a2_after]
        )
        assert [a.id for a in result] == ["a1", "a2"]
        assert result[0].handle == "first"


# ===========================================================================
# TARGET 2C: autoclip.clip.resolve_allowed_sources
# ===========================================================================

class TestResolveAllowedSourcesMutantKillers:
    def test_playlists_channels_handles_dedup_and_cfg_forwarding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills playlist conditions, channel handle lstrip('@'), dedup, cfg arg forwarding, and origin=''."""
        import autoclip.research.allowed as allowed_mod

        cfg = _make_cfg(tmp_path)
        camp = _make_campaign(
            "c1",
            source_footage_urls=[
                "https://example.com/raw?tok=1",
                "https://example.com/raw?tok=2",  # duplicates after cleaning
                "   ",
            ],
        )

        seen_args: list[tuple[Any, Any]] = []
        fake_entries = [
            AllowedEntry(
                kind="channel",
                url="https://www.youtube.com/@CreatorOne?si=abc",
                platform="youtube",
                handle="@CreatorOne",
                channel_id="UC_ONE",
            ),
            # Duplicate handle differing only in case, plus leading 'X@' to kill lstrip('XX@XX') and rstrip('@')
            AllowedEntry(
                kind="channel",
                url="https://www.youtube.com/@creatorone",
                platform="youtube",
                handle="creatorone",
                channel_id="uc_one",
            ),
            AllowedEntry(
                kind="channel",
                url="",
                platform="youtube",
                handle="X@KeepX@",
                channel_id="",
            ),
            AllowedEntry(
                kind="playlist",
                url="https://www.youtube.com/playlist?list=PL_B&si=drop",
                platform="youtube",
                playlist_id="PL_B",
            ),
            # Duplicate playlist -> must be deduplicated
            AllowedEntry(
                kind="playlist",
                url="https://www.youtube.com/playlist?list=PL_B",
                platform="youtube",
                playlist_id="PL_B",
            ),
            # Second distinct playlist -> sorted order ["PL_A", "PL_B"]
            AllowedEntry(
                kind="playlist",
                url="https://www.youtube.com/playlist?list=PL_A",
                platform="youtube",
                playlist_id="PL_A",
            ),
            # Playlist with empty playlist_id -> must be ignored
            AllowedEntry(
                kind="playlist",
                url="https://www.youtube.com/playlist",
                platform="youtube",
                playlist_id="",
            ),
            # Non-playlist with playlist_id -> must NOT be added to playlist_ids
            AllowedEntry(
                kind="video",
                url="https://www.youtube.com/watch?v=vid1&list=PL_NOT_A_PLAYLIST",
                platform="youtube",
                playlist_id="PL_NOT_A_PLAYLIST",
                video_id="vid1",
            ),
        ]

        def fake_resolve_allowed(campaign_arg: Any, cfg_arg: Any) -> Any:
            seen_args.append((campaign_arg, cfg_arg))
            return SimpleNamespace(entries=fake_entries)

        monkeypatch.setattr(allowed_mod, "resolve_allowed", fake_resolve_allowed)

        # Pass source=Source(...) with conn=None -> must not touch research.origin_url and origin == ""
        src = Source(campaign_id="c1", path=str(tmp_path / "src.mp4"), sha256="abc123")
        res = clipmod.resolve_allowed_sources(None, camp, src, cfg=cfg)

        assert seen_args == [(camp, cfg)]
        assert res["source_origin_url"] == ""
        assert res["playlist_ids"] == ["PL_A", "PL_B"]
        assert res["channels"] == [
            "@CreatorOne",
            "UC_ONE",
            "https://www.youtube.com/@CreatorOne",
            "@X@KeepX@",
        ]
        assert res["source_urls"] == [
            "https://example.com/raw",
            "https://www.youtube.com/@CreatorOne",
            "https://www.youtube.com/@creatorone",
            "https://www.youtube.com/playlist?list=PL_B",
            "https://www.youtube.com/playlist?list=PL_A",
            "https://www.youtube.com/playlist",
            "https://www.youtube.com/watch?v=vid1&list=PL_NOT_A_PLAYLIST",
        ]

    def test_exception_fallback_extracts_all_youtube_channel_url_forms_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills all 16 exception-fallback mutants (/@, /channel/, /c/, /user/, youtube.com/ check, case)."""
        import autoclip.research.allowed as allowed_mod

        def explode(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("resolver boom")

        monkeypatch.setattr(allowed_mod, "resolve_allowed", explode)

        camp = _make_campaign(
            "c1",
            source_footage_urls=[
                "https://YOUTUBE.COM/@UpperHandle?si=track",
                "https://www.youtube.com/channel/UC999888",
                "https://www.youtube.com/c/CustomCreator",
                "https://www.youtube.com/user/LegacyCreator",
                "https://www.youtube.com/watch?v=notAChannel",
                "https://vimeo.com/@notYouTube",
                "https://example.com/channel/notYouTube",
            ],
        )

        res = clipmod.resolve_allowed_sources(None, camp, None, cfg=None)
        assert res["channels"] == [
            "https://YOUTUBE.COM/@UpperHandle",
            "https://www.youtube.com/channel/UC999888",
            "https://www.youtube.com/c/CustomCreator",
            "https://www.youtube.com/user/LegacyCreator",
        ]
        assert res["playlist_ids"] == []
        assert res["source_origin_url"] == ""

    def test_source_origin_url_not_queried_when_source_none_even_if_conn_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills `if source is not None or conn is not None:` mutant."""
        import autoclip.research as research_mod
        import autoclip.research.allowed as allowed_mod

        monkeypatch.setattr(allowed_mod, "resolve_allowed", lambda c, cfg: SimpleNamespace(entries=[]))
        origin_called = False

        def spy_origin(conn: Any, sha: str) -> str:
            nonlocal origin_called
            origin_called = True
            return "https://youtu.be/should_not_run"

        monkeypatch.setattr(research_mod, "origin_url", spy_origin)
        cfg = _make_cfg(tmp_path)
        conn = dbmod.connect(cfg)
        try:
            res = clipmod.resolve_allowed_sources(conn, _make_campaign(), None)
        finally:
            conn.close()

        assert not origin_called
        assert res["source_origin_url"] == ""

        # Also: source present with conn=None must NOT call research.origin_url
        src = Source(campaign_id="camp-1", path="/tmp/v.mp4", sha256="sha-x")
        res2 = clipmod.resolve_allowed_sources(None, _make_campaign(), src)
        assert not origin_called
        assert res2["source_origin_url"] == ""


# ===========================================================================
# TARGET 2D: autoclip.clip.format_clip_context_block
# ===========================================================================

class TestFormatClipContextBlockMutantKillers:
    def test_empty_inputs_return_empty_string(self) -> None:
        assert clipmod.format_clip_context_block([], {}) == ""
        assert clipmod.format_clip_context_block([], {"channels": ["  "], "source_urls": [""], "source_origin_url": ""}) == ""

    def test_exact_formatted_context_block_with_multiple_accounts_and_sources(self, tmp_path: Path) -> None:
        """Asserts exact full block string to kill all 55 formatting/delimiter/label/getattr mutants."""
        acct1 = _make_acct(
            tmp_path,
            "acc1",
            platform="instagram",
            niche="gaming",
            handle="clipper1",  # no leading @
            only_campaigns=("c1", "  ", "c2"),
        )
        acct2 = _make_acct(
            tmp_path,
            "acc2",
            platform="youtube",
            niche="music",
            handle="@already_at",  # already starts with @
            only_campaigns=(),
        )
        bare_duck = SimpleNamespace(id="bare_id")  # missing handle/platform/niche/only_campaigns

        allowed_sources = {
            "channels": ["@ch1", "   ", "@ch2"],
            "source_urls": ["https://a.example/1", "", "https://a.example/2"],
            "source_origin_url": "https://youtu.be/xyz123",
        }

        block = clipmod.format_clip_context_block([acct1, acct2, bare_duck], allowed_sources)
        expected = "\n".join(
            [
                "[Autoclip Target Context]",
                (
                    "Target accounts: "
                    "acc1 (@clipper1, platform=instagram, niche=gaming, only_campaigns=c1,c2); "
                    "acc2 (@already_at, platform=youtube, niche=music); "
                    "bare_id"
                ),
                "Connected YouTube channels: @ch1, @ch2",
                "Allowed source URLs: https://a.example/1, https://a.example/2",
                "Current source origin: https://youtu.be/xyz123",
            ]
        )
        assert block == expected

    def test_empty_and_missing_account_fields_never_produce_placeholder_text(self) -> None:
        """Kills `or 'XXXX'` and `getattr(..., 'XXXX')` fallbacks for empty/missing attrs."""
        empty_acct = SimpleNamespace(id="", handle="", platform="", niche="", only_campaigns=("", "  "))
        missing_all = SimpleNamespace()
        block = clipmod.format_clip_context_block([empty_acct, missing_all], {"source_origin_url": ""})
        assert block == "[Autoclip Target Context]\nTarget accounts: ; "
        assert "XXXX" not in block


# ===========================================================================
# TARGET 2E: autoclip.clip.build_options
# ===========================================================================

class TestBuildOptionsMutantKillers:
    def test_explicit_target_accounts_picks_index_zero_for_primary_niche_and_exact_schema(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills primary_account=None / resolved_accounts[1] / account=None and nested target_accounts key mutants."""
        music_acct = _make_acct(
            tmp_path,
            "m1",
            platform="instagram",
            niche="music and podcasts",
            handle="music_clipper",
            only_campaigns=("camp-gen",),
        )
        gaming_acct = _make_acct(
            tmp_path,
            "g1",
            platform="youtube",
            niche="gaming and esports",
            handle="",
            only_campaigns=(),
        )
        duck_acct = SimpleNamespace(
            id="d1",
            platform="instagram",
            niche="music and podcasts",
            handle="",
            active=True,
            # intentionally omits only_campaigns attribute
        )
        cfg = _make_cfg(
            tmp_path,
            [gaming_acct, music_acct],
            settings={"vo": True, "vo_engine": "elevenlabs"},
        )
        camp = _make_campaign(
            "camp-gen",
            title="Creator Interviews",
            kind="clipping",
            platforms=["instagram", "youtube"],
            brief_text="Highlight funny moments and credit @creator",
            required_mentions=["@creator"],
            source_footage_urls=["https://www.youtube.com/@CreatorChan?si=drop"],
        )

        # Spy on resolve_allowed_sources and _research_options to verify exact argument forwarding
        seen_allowed_cfg: list[Any] = []
        real_resolve_allowed = clipmod.resolve_allowed_sources

        def spy_resolve_allowed(conn: Any, c: Any, s: Any = None, *, cfg: Any = None) -> dict[str, Any]:
            seen_allowed_cfg.append(cfg)
            return real_resolve_allowed(conn, c, s, cfg=cfg)

        seen_research_args: list[tuple[Any, Any, Any]] = []

        def spy_research_options(conn: Any, c: Any, s: Any = None) -> dict[str, Any]:
            seen_research_args.append((conn, c, s))
            return {"moment_hints": [], "reference_hooks": []}

        monkeypatch.setattr(clipmod, "resolve_allowed_sources", spy_resolve_allowed)
        monkeypatch.setattr(clipmod, "_research_options", spy_research_options)

        conn = dbmod.connect(cfg)
        try:
            src = Source(campaign_id="camp-gen", path=str(tmp_path / "video.mp4"), sha256="sha-vid")
            opts = clipmod.build_options(
                conn,
                cfg,
                camp,
                src,
                target_accounts=[music_acct, gaming_acct, duck_acct],
            )
        finally:
            conn.close()

        assert seen_allowed_cfg == [cfg]
        assert seen_research_args == [(conn, camp, src)]

        # primary_account MUST be resolved_accounts[0] (music_acct), NOT gaming_acct or None
        assert opts["niche"] == "music and podcasts"
        assert opts["credit_text"] == "Clip from @creator"
        assert opts["rotation_offset"] == 0
        assert opts["vo"] is True
        assert opts["vo_engine"] == "elevenlabs"
        assert opts["no_speech_fallback"] == "action"

        assert "target_accounts" in opts
        assert "allowed_sources" in opts
        assert "source_origin_url" in opts
        assert opts["source_origin_url"] == opts["allowed_sources"]["source_origin_url"]

        assert opts["target_accounts"] == [
            {
                "account_id": "m1",
                "handle": "music_clipper",
                "platform": "instagram",
                "niche": "music and podcasts",
                "only_campaigns": ["camp-gen"],
            },
            {
                "account_id": "g1",
                "handle": "",
                "platform": "youtube",
                "niche": "gaming and esports",
            },
            {
                "account_id": "d1",
                "handle": "",
                "platform": "instagram",
                "niche": "music and podcasts",
            },
        ]
        # Base brief AND context block both present -> joined by \n\n
        assert opts["brief_text"].startswith("Highlight funny moments and credit @creator\n\n[Autoclip Target Context]\n")

        # Verify empty platform serializes as "" (not "XXXX") when campaign.platforms is unrestricted
        empty_plat_acct = _make_acct(tmp_path, "ep1", platform="", niche="", handle="")
        open_camp = _make_campaign("camp-open", platforms=[])
        conn2 = dbmod.connect(cfg)
        try:
            open_opts = clipmod.build_options(conn2, cfg, open_camp, None, target_accounts=[empty_plat_acct])
        finally:
            conn2.close()
        assert open_opts["target_accounts"] == [{"account_id": "ep1", "handle": "", "platform": "", "niche": ""}]

    def test_target_accounts_none_keeps_primary_account_none_and_uses_default_vo_settings(
        self, tmp_path: Path
    ) -> None:
        """Kills `target_accounts or resolved_accounts` and default vo/vo_engine mutants."""
        empty_niche_first = _make_acct(tmp_path, "a0", platform="instagram", niche="", handle="empty_n")
        gaming_second = _make_acct(tmp_path, "a1", platform="instagram", niche="gaming and esports", handle="g_n")
        cfg = _make_cfg(tmp_path, [empty_niche_first, gaming_second], settings={})
        camp = _make_campaign("camp-1", title="Creator Clips", platforms=["instagram"], brief_text="")

        conn = dbmod.connect(cfg)
        try:
            opts = clipmod.build_options(conn, cfg, camp, None, target_accounts=None)
        finally:
            conn.close()

        # If primary_account were wrongly set to resolved_accounts[0] (empty_niche_first), niche would be ""!
        # With primary_account=None, _account_niche skips empty_niche_first and picks gaming_second.
        assert opts["niche"] == "gaming and esports"
        assert opts["vo"] is False
        assert opts["vo_engine"] == "kokoro"
        # Empty brief_text with non-empty context_block must NOT have leading \n\n or "XXXX"
        assert opts["brief_text"].startswith("[Autoclip Target Context]\n")
        assert "XXXX" not in opts["brief_text"]

    def test_brief_only_without_context_block_and_music_campaign_no_speech_fallback(
        self, tmp_path: Path
    ) -> None:
        """Kills enriched_brief ternary mutations and campaign.kind missing/empty mutations."""
        cfg = _make_cfg(tmp_path, [], settings={})
        camp = _make_campaign("camp-brief", title="Solo Brief", kind="music", brief_text="  Keep it punchy  ")
        conn = dbmod.connect(cfg)
        try:
            opts = clipmod.build_options(conn, cfg, camp, None)
            # Also test duck-typed campaign lacking kind/min_length_s/max_length_s attributes
            duck_camp = SimpleNamespace(
                id="camp-duck",
                title="Duck",
                platforms=["instagram"],
                brief_text="Duck brief",
                source_footage_urls=[],
                required_mentions=[],
                score_factors={},
            )
            duck_opts = clipmod.build_options(conn, cfg, duck_camp, None)  # type: ignore[arg-type]
        finally:
            conn.close()

        assert opts["brief_text"] == "Keep it punchy"
        assert opts["no_speech_fallback"] == "music"
        assert opts["music_video"] is True
        assert not opts.get("action_text_from_frames")
        assert duck_opts["brief_text"] == "Duck brief"
        assert duck_opts["no_speech_fallback"] == "action"
        assert duck_opts.get("action_text_from_frames") is True

    def test_length_clamping_min_max_and_inversion_boundaries(self, tmp_path: Path) -> None:
        """Kills all c_min / c_max / lo / hi clamping and lo > hi inversion mutants."""
        cfg = _make_cfg(tmp_path, [])
        conn = dbmod.connect(cfg)
        try:
            # 1. Brief has 15-60s; campaign tightens to 25-50s -> lo=25, hi=50
            c1 = _make_campaign("c1", brief_text="Clips must be 15-60 seconds", min_length_s=25.0, max_length_s=50.0)
            o1 = clipmod.build_options(conn, cfg, c1, None)
            assert o1["min_length_s"] == 25.0
            assert o1["max_length_s"] == 50.0

            # 2. Brief has 20-45s; campaign is looser 10-90s -> lo=20 (max), hi=45 (min)
            c2 = _make_campaign("c2", brief_text="Clips must be 20-45 seconds", min_length_s=10.0, max_length_s=90.0)
            o2 = clipmod.build_options(conn, cfg, c2, None)
            assert o2["min_length_s"] == 20.0
            assert o2["max_length_s"] == 45.0

            # 3. Brief has NO limits; campaign specifies 18-42s -> lo=18, hi=42
            c3 = _make_campaign("c3", brief_text="No duration mentioned", min_length_s=18.0, max_length_s=42.0)
            o3 = clipmod.build_options(conn, cfg, c3, None)
            assert o3["min_length_s"] == 18.0
            assert o3["max_length_s"] == 42.0

            # 4. Inversion lo > hi: brief asks min 50s, campaign caps max 30s with c_min=12s -> lo resets to 12.0
            c4 = _make_campaign("c4", brief_text="at least 50 seconds", min_length_s=12.0, max_length_s=30.0)
            o4 = clipmod.build_options(conn, cfg, c4, None)
            assert o4["min_length_s"] == 12.0
            assert o4["max_length_s"] == 30.0

            # 5. Inversion lo > hi with c_min=None: brief asks min 50s, campaign caps max 30s -> lo stays 50.0
            c5 = _make_campaign("c5", brief_text="at least 50 seconds", min_length_s=None, max_length_s=30.0)
            o5 = clipmod.build_options(conn, cfg, c5, None)
            assert o5["min_length_s"] == 50.0
            assert o5["max_length_s"] == 30.0

            # 6. Exact equality lo == hi: brief asks at least 30s, campaign c_min=10s, c_max=30s -> lo stays 30.0 (kills lo >= hi)
            c6 = _make_campaign("c6", brief_text="at least 30 seconds", min_length_s=10.0, max_length_s=30.0)
            o6 = clipmod.build_options(conn, cfg, c6, None)
            assert o6["min_length_s"] == 30.0
            assert o6["max_length_s"] == 30.0
        finally:
            conn.close()

    def test_own_sha_empty_and_none_source_do_not_skip_sentinel_sha_phash(self, tmp_path: Path) -> None:
        """Kills `own_sha = 'XXXX'` and `row['source_sha256'] or 'XXXX'` mutants."""
        cfg = _make_cfg(tmp_path, [])
        camp = _make_campaign("c1")
        conn = dbmod.connect(cfg)
        try:
            # Insert a posted clip whose source_sha256 is literally "XXXX" and another with ""
            conn.execute(
                "INSERT INTO clips (id, campaign_id, source_sha256, path, status, json) VALUES (?, ?, ?, ?, ?, ?)",
                ("clip-xxxx", "c1", "XXXX", "/tmp/a.mp4", "ready", json.dumps({"phash": "phash_from_xxxx"})),
            )
            conn.execute(
                "INSERT INTO posts (clip_id, account_id, platform, idempotency_key, status) VALUES (?, ?, ?, ?, ?)",
                ("clip-xxxx", "acc1", "instagram", "idem-xxxx", "published"),
            )
            conn.execute(
                "INSERT INTO clips (id, campaign_id, source_sha256, path, status, json) VALUES (?, ?, ?, ?, ?, ?)",
                ("clip-empty", "c1", "", "/tmp/b.mp4", "ready", json.dumps({"phash": "phash_from_empty"})),
            )
            conn.execute(
                "INSERT INTO posts (clip_id, account_id, platform, idempotency_key, status) VALUES (?, ?, ?, ?, ?)",
                ("clip-empty", "acc1", "instagram", "idem-empty", "published"),
            )
            conn.commit()

            opts_none = clipmod.build_options(conn, cfg, camp, None)
            assert opts_none["known_phashes"] == ["phash_from_empty", "phash_from_xxxx"]
            assert opts_none["rotation_offset"] == 2

            empty_src = Source(campaign_id="c1", path="/tmp/new.mp4", sha256="")
            opts_empty = clipmod.build_options(conn, cfg, camp, empty_src)
            assert opts_empty["known_phashes"] == ["phash_from_empty", "phash_from_xxxx"]

            xxxx_src = Source(campaign_id="c1", path="/tmp/x.mp4", sha256="XXXX")
            opts_xxxx = clipmod.build_options(conn, cfg, camp, xxxx_src)
            # Only clip-xxxx should be skipped; clip-empty (whose source_sha256 is "") MUST remain!
            assert opts_xxxx["known_phashes"] == ["phash_from_empty"]
        finally:
            conn.close()


# ===========================================================================
# TARGET 2F: autoclip.clip.write_evidence
# ===========================================================================

class TestWriteEvidenceMutantKillers:
    def test_write_evidence_persists_all_core_and_clip_context_fields_with_indent_1_and_default_str(
        self, tmp_path: Path
    ) -> None:
        """Kills all 22 clip_context mutants plus core keys, indent=1, and default=str mutants."""
        clip_path = tmp_path / "clip_01.mp4"
        clip_path.write_bytes(b"fake-mp4")
        rec = ClipRecord(
            id="cid-42",
            campaign_id="camp-1",
            source_sha256="sha-999",
            path=str(clip_path),
            duration_s=28.5,
            score=8.7,
            caption_preset="bold_pop",
            card_style="neon_box",
            phash="a1b2c3d4",
            originality=["crop_zoom"],
        )
        src = Source(campaign_id="camp-1", path=str(tmp_path / "src_video.mp4"), sha256="sha-999")
        entry = {
            "evidence": {
                "artifact_path": Path("/tmp/extra_path"),  # requires default=str
                "label": "café 🎬",  # UTF-8 content
            }
        }
        clip_context = {
            "target_accounts": [
                {"account_id": "acc1", "handle": "h1", "platform": "instagram", "niche": "gaming"}
            ],
            "allowed_sources": {
                "channels": ["@CreatorOne"],
                "source_urls": ["https://www.youtube.com/@CreatorOne"],
                "playlist_ids": ["PL1"],
                "source_origin_url": "https://youtu.be/origin1",
            },
            "source_origin_url": "https://youtu.be/origin1",
        }

        out = clipmod.write_evidence(clip_path, rec, src, entry, mode="llm", clip_context=clip_context)
        assert out == clip_path.with_suffix(".evidence.json")

        raw_text = out.read_text(encoding="utf-8")
        # Verify indent=1 specifically (not None / compact, not indent=2)
        lines = raw_text.splitlines()
        assert len(lines) > 5
        assert lines[1].startswith(' "') and not lines[1].startswith('  "')

        ev = json.loads(raw_text)
        assert ev["clip_id"] == "cid-42"
        assert ev["source_sha256"] == "sha-999"
        assert ev["source_path"] == str(src.path)
        assert ev["caption_preset"] == "bold_pop"
        assert ev["card_style"] == "neon_box"
        assert ev["mode"] == "llm"
        assert ev["artifact_path"] == str(Path("/tmp/extra_path"))
        assert ev["label"] == "café 🎬"
        assert ev["target_accounts"] == clip_context["target_accounts"]
        assert ev["allowed_sources"] == clip_context["allowed_sources"]
        assert ev["source_origin_url"] == "https://youtu.be/origin1"

    def test_write_evidence_empty_clip_context_subkeys_use_clean_defaults(self, tmp_path: Path) -> None:
        """Kills `or 'XXXX'` and `and []/{}/''` defaults when clip_context dict has falsy subkeys."""
        clip_path = tmp_path / "clip_02.mp4"
        rec = ClipRecord(id="cid-2", campaign_id="camp-1", source_sha256="sha-2", path=str(clip_path))
        src = Source(campaign_id="camp-1", path="/tmp/src2.mp4", sha256="sha-2")

        out = clipmod.write_evidence(
            clip_path,
            rec,
            src,
            {},
            clip_context={"target_accounts": None, "allowed_sources": None, "source_origin_url": None},
        )
        ev = json.loads(out.read_text(encoding="utf-8"))
        assert ev["target_accounts"] == []
        assert ev["allowed_sources"] == {}
        assert ev["source_origin_url"] == ""

    def test_write_evidence_without_clip_context_omits_context_keys(self, tmp_path: Path) -> None:
        clip_path = tmp_path / "clip_03.mp4"
        rec = ClipRecord(id="cid-3", campaign_id="camp-1", source_sha256="sha-3", path=str(clip_path))
        src = Source(campaign_id="camp-1", path="/tmp/src3.mp4", sha256="sha-3")

        out = clipmod.write_evidence(clip_path, rec, src, {}, clip_context=None)
        ev = json.loads(out.read_text(encoding="utf-8"))
        assert "target_accounts" not in ev
        assert "allowed_sources" not in ev
        assert "source_origin_url" not in ev

    def test_write_evidence_passes_explicit_utf8_encoding_for_windows_parity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kills encoding=None / omitted encoding mutants that would fail under Windows cp1252."""
        clip_path = tmp_path / "clip_04.mp4"
        rec = ClipRecord(id="cid-4", campaign_id="camp-1", source_sha256="sha-4", path=str(clip_path))
        src = Source(campaign_id="camp-1", path="/tmp/src4.mp4", sha256="sha-4")

        real_write_text = Path.write_text
        seen_encodings: list[Any] = []

        def spy_write_text(self: Path, data: str, encoding: str | None = None, *args: Any, **kwargs: Any) -> int:
            seen_encodings.append(encoding)
            return real_write_text(self, data, encoding=encoding, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", spy_write_text)
        clipmod.write_evidence(clip_path, rec, src, {"evidence": {"note": "café 🎬"}}, clip_context=None)

        assert len(seen_encodings) == 1
        assert isinstance(seen_encodings[0], str) and seen_encodings[0].lower() == "utf-8"
