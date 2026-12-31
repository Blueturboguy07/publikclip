"""publikclip CLI.

Doubles as the desktop app's sidecar: with --jsonl every progress event and
the final result are emitted as one JSON object per stdout line, so the
Tauri shell just spawns `publikclip --jsonl run <source>` and streams.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import _compat, config
from .jobs import queue


def _stages(profile: str = "default") -> list[queue.Stage]:
    # Grows per milestone: ingest → asr → diarize → events → candidates →
    # score → camera → render. Stage imports are deferred so `publikclip
    # jobs` doesn't pay the torch import tax.
    from .asr.stage import AsrStage
    from .camera.stage import CameraStage
    from .candidates.stage import CandidatesStage
    from .diarize.stage import DiarizeStage
    from .events.stage import EventsStage
    from .ingest.stage import IngestStage
    from .render.stage import RenderStage
    from .research.stage import ResearchStage
    from .scoring.stage import ScoreStage

    stages: list[queue.Stage] = [
        IngestStage(),
        AsrStage(),
        ResearchStage(),
        DiarizeStage(),
        EventsStage(),
        CandidatesStage(),
        ScoreStage(),
        CameraStage(),
        RenderStage(),
    ]
    if profile == "autoclip":
        # Plans which clips to make and how (hook rules, buckets, originality
        # layer, pre-publish score) between scoring and camera direction.
        from .autoclip_profile.stage import AutoclipStage

        stages.insert(stages.index(next(s for s in stages if s.name == "camera")), AutoclipStage())
    return stages


def _progress_printer(jsonl: bool):
    def emit(stage: str, fraction: float, message: str, **extra) -> None:
        if jsonl:
            print(
                json.dumps(
                    {"event": "progress", "stage": stage, "fraction": fraction, "message": message, **extra}
                ),
                flush=True,
            )
        else:
            pct = f"{fraction * 100:5.1f}%" if fraction >= 0 else "  ...."
            print(f"[{stage:<10}] {pct} {message}", file=sys.stderr, flush=True)

    return emit


def _emit_result(jsonl: bool, payload: dict) -> None:
    if jsonl:
        print(json.dumps({"event": "result", **payload}), flush=True)
    else:
        print(json.dumps(payload, indent=2))


def _uv_binary() -> str:
    """The uv that runs the one-time dependency sync.

    A desktop launch (Finder, the Start menu) hands the app a bare PATH —
    /usr/bin:/bin:/usr/sbin:/sbin on macOS — so a uv installed anywhere a
    terminal would find it is invisible here, and looking it up by name is
    exactly how a packaged app died on first run with `No such file or
    directory: 'uv'`. The shell passes the uv it bundles as PUBLIKCLIP_UV;
    `uv run` also exports its own path as UV; PATH is the last resort (dev
    shells, CI).
    """
    import os
    import shutil

    for var in ("PUBLIKCLIP_UV", "UV"):
        candidate = os.environ.get(var)
        if candidate and os.path.exists(candidate):
            return candidate
    return shutil.which("uv") or "uv"


def _ensure_group_deps(
    group: str, marker_name: str, exact: bool, emit, message: str
) -> tuple[bool, str | None]:
    """Sync one uv dependency-group into the app's env, once, as a reportable
    step. `exact=False` passes `--inexact`, so syncing a small group never
    uninstalls a bigger one that is already in (uv sync makes the env match
    exactly by default)."""
    import csv
    import subprocess
    from pathlib import Path

    marker = config.home_dir() / marker_name
    if marker.exists():
        return True, None

    emit("env", -1, message)
    pipeline_dir = Path(__file__).resolve().parent.parent
    uv_bin = _uv_binary()
    label = f"`uv sync --group {group}`"
    # --frozen for the same reason main.rs passes it: in a packaged build
    # pipeline_dir is inside the app bundle, and re-locking would write
    # uv.lock there. UV_PROJECT_ENVIRONMENT (set by the shell that spawned
    # us) keeps the venv itself out too.
    args = [uv_bin, "--directory", str(pipeline_dir), "sync", "--frozen"]
    if not exact:
        args.append("--inexact")
    args += ["--group", group]
    # A stop in the middle of an earlier install leaves packages with missing files, and uv
    # takes them for installed: every later run then failed on an import. The name comes from
    # the folder, because METADATA can be one of the missing files.
    for info in (found for entry in sys.path for found in Path(entry).glob("*.dist-info")):
        record = info / "RECORD"
        rows = list(csv.reader(record.read_text(encoding="utf-8").splitlines())) if record.exists() else []
        if not (rows and all((info.parent / row[0]).exists() for row in rows)):
            args += ["--reinstall-package", info.stem.rpartition("-")[0]]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
    except Exception as err:  # noqa: BLE001 — surface, don't crash silently
        return False, f"could not start {label}: {err}"

    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-12:])
        return False, tail or f"{label} exited {proc.returncode}"

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("ok")
    except OSError:
        pass  # best-effort cache; a missing marker just re-syncs (fast, no-op) next run
    return True, None


def _ensure_pipeline_deps(jsonl: bool, emit) -> tuple[bool, str | None]:
    """First-run bootstrap for the `pipeline` dependency-group (whisperx,
    torch-via-whisperx, opencv, speechbrain, ...).

    That group is deliberately NOT one of uv's default-groups (see
    pyproject.toml) — a bare `uv run publikclip ...` (exactly what the
    desktop app's sidecar spawns) would otherwise try to sync it, and every
    dependency in the whole graph, before `main()` gets to run at all: if
    that opaque pre-launch sync fails (no network, a blocked host, a first
    run interrupted), the child exits non-zero having written to stdout
    only ever once `job` has already been printed by `_execute()` below.

    Returns (ok, error_message). On failure, error_message is the real
    stderr tail from `uv sync`, suitable for `_emit_result`.
    """
    del jsonl  # progress goes through `emit`, which already knows the mode
    return _ensure_group_deps(
        "pipeline",
        ".pipeline_deps_synced",
        True,
        emit,
        "Installing pipeline dependencies (one-time setup)…",
    )


def _ensure_net_deps(jsonl: bool, emit) -> tuple[bool, str | None]:
    """The `net` group (httpx) for the commands the Library and Loop screens
    run — `audio …` and `ig …` — whose modules import httpx at load.

    Before the first clip job has run `_ensure_pipeline_deps`, httpx is not
    in the env at all, and opening either screen on a fresh install died with
    `ig tool produced no JSON: Traceback … No module named 'httpx'`. This
    group is a few small pure-Python packages, so syncing it on demand costs
    seconds, not the pipeline group's multi-GB download. `--inexact` (see
    `_ensure_group_deps`) is what keeps this sync from uninstalling the
    pipeline group once that is in; the pipeline group includes `net`, so
    its marker means this one is already satisfied.
    """
    del jsonl
    if (config.home_dir() / ".pipeline_deps_synced").exists():
        return True, None
    return _ensure_group_deps(
        "net",
        ".net_deps_synced",
        False,
        emit,
        "Installing the app's network library (one-time setup)…",
    )


def _net_ready(args: argparse.Namespace) -> bool:
    """Gate for `ig` and `audio`: run the one-time `net` sync first and, when
    it cannot happen, answer with the one JSON line the shell's ig_tool /
    edit_tool contract expects instead of a traceback."""
    ok, err = _ensure_net_deps(args.jsonl, _progress_printer(args.jsonl))
    if ok:
        return True
    message = f"Couldn't install the app's network library (one-time setup): {err}"
    # `event` and `stage` are for the starter pack, whose end the app waits for on its event stream.
    end = {"event": "result", "stage": getattr(args, "audio_cmd", None), "ok": False, "error": message}
    print(json.dumps(end), flush=True)
    return False


    emit("env", -1, "Installing pipeline dependencies (one-time setup)…")
    pipeline_dir = Path(__file__).resolve().parent.parent
    uv_bin = _uv_binary()
    try:
        proc = subprocess.run(
            # --frozen for the same reason main.rs passes it: in a packaged
            # build pipeline_dir is inside the app bundle, and re-locking
            # would write uv.lock there. UV_PROJECT_ENVIRONMENT (set by the
            # shell that spawned us) keeps the venv itself out too.
            [uv_bin, "--directory", str(pipeline_dir), "sync", "--frozen", "--group", "pipeline"],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=3600,
        )
    except Exception as err:  # noqa: BLE001 — surface, don't crash silently
        return False, f"could not start `uv sync --group pipeline`: {err}"

    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-12:])
        return False, tail or f"`uv sync --group pipeline` exited {proc.returncode}"

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("ok")
    except OSError:
        pass  # best-effort cache; a missing marker just re-syncs (fast, no-op) next run
    return True, None


def _profile_args_given(args: argparse.Namespace) -> bool:
    return any(
        getattr(args, name, None) not in (None, False)
        for name in (
            "profile", "autoclip_config", "length_bucket", "max_length", "rotation_offset", "vo", "vo_engine",
            "headline_optional", "moment_hints",
        )
    )


def _apply_profile(settings: config.Settings, args: argparse.Namespace) -> None:
    """`--profile autoclip` and its options. Without them nothing changes."""
    from pathlib import Path

    if getattr(args, "profile", None):
        settings.profile = args.profile
    if settings.profile != "autoclip":
        return
    from .autoclip_profile.options import AutoclipOptions

    opts = dict(settings.autoclip)
    if args.autoclip_config:
        opts.update(json.loads(Path(args.autoclip_config).read_text(encoding="utf-8")))
    if args.length_bucket:
        opts["length_bucket"] = args.length_bucket
    if args.max_length is not None:
        opts["max_length_s"] = args.max_length
    if args.rotation_offset is not None:
        opts["rotation_offset"] = args.rotation_offset
    if args.vo:
        opts["vo"] = True
    if args.vo_engine:
        opts["vo_engine"] = args.vo_engine
    if getattr(args, "headline_optional", False):
        opts["headline_optional"] = True
    if args.captions:
        opts["caption_pinned"] = True
    settings.autoclip = AutoclipOptions.from_json(opts).to_json()


def _load_moment_hints(path: str) -> tuple[list[dict], list[str]]:
    """Read a --moment-hints file: either {"moment_hints": [...], "reference_hooks": [...], ...}
    or a bare list of hint dicts. Raises ValueError on anything else."""
    from pathlib import Path

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read moment hints file {path}: {exc}") from exc
    if isinstance(data, list):
        return [h for h in data if isinstance(h, dict)], []
    if isinstance(data, dict):
        hints = data.get("moment_hints") or []
        hooks = data.get("reference_hooks") or []
        if not isinstance(hints, list) or not isinstance(hooks, list):
            raise ValueError("moment hints file: moment_hints and reference_hooks must be lists")
        return [h for h in hints if isinstance(h, dict)], [str(x) for x in hooks if isinstance(x, str)]
    raise ValueError("moment hints file must hold an object or a list")


def _apply_moment_hints(settings: config.Settings, args: argparse.Namespace) -> None:
    """`--moment-hints <file>`: store the hints in the job settings (so a resume keeps them);
    reference hooks go to the autoclip options when that profile is on."""
    path = getattr(args, "moment_hints", None)
    if not path:
        return
    hints, hooks = _load_moment_hints(path)
    settings.moment_hints = hints
    if hooks and settings.profile == "autoclip":
        from .autoclip_profile.options import AutoclipOptions

        opts = dict(settings.autoclip)
        opts["reference_hooks"] = hooks
        settings.autoclip = AutoclipOptions.from_json(opts).to_json()


def cmd_run(args: argparse.Namespace) -> int:
    source = args.source
    source_type = "url" if source.startswith(("http://", "https://")) else "file"
    settings = config.Settings()
    if args.llm:
        settings.llm_mode = args.llm
    if args.captions:
        settings.caption_preset = args.captions
    if args.camera:
        settings.camera.speaker_change = args.camera
    _apply_profile(settings, args)
    try:
        _apply_moment_hints(settings, args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    job = queue.create_job(source_type, source, json.dumps(settings.to_json()))
    return _execute(job, args.jsonl)


def cmd_resume(args: argparse.Namespace) -> int:
    job = queue.get_job(args.job_id)
    if job is None:
        print(f"No job {args.job_id}", file=sys.stderr)
        return 2
    if args.llm or args.captions or args.camera or _profile_args_given(args):
        settings = config.Settings.from_json(json.loads(job.settings_json))
        if args.llm:
            settings.llm_mode = args.llm
        if args.captions:
            settings.caption_preset = args.captions
        if args.camera:
            settings.camera.speaker_change = args.camera
        _apply_profile(settings, args)
        try:
            _apply_moment_hints(settings, args)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        new_json = json.dumps(settings.to_json())
        with queue._connect() as conn:  # noqa: SLF001 — CLI is a queue friend
            conn.execute("UPDATE jobs SET settings_json = ? WHERE id = ?", (new_json, job.id))
        job = queue.get_job(args.job_id)
    return _execute(job, args.jsonl)


def _execute(job: queue.Job, jsonl: bool) -> int:
    emit = _progress_printer(jsonl)
    if jsonl:
        print(json.dumps({"event": "job", "job_id": job.id, "dir": str(job.dir)}), flush=True)
    else:
        print(f"job {job.id} → {job.dir}", file=sys.stderr)
    ok, err = _ensure_pipeline_deps(jsonl, emit)
    if not ok:
        message = f"Couldn't install pipeline dependencies (one-time setup): {err}"
        # run_stages() never ran, so nothing else will move this job off
        # "pending" -- record the failure here or the row stays pending
        # forever and `publikclip jobs` shows it as still queued.
        queue.set_job_status(job.id, "failed", message)
        _emit_result(jsonl, {"ok": False, "job_id": job.id, "error": message})
        return 1
    try:
        job_settings = config.Settings.from_json(json.loads(job.settings_json))
        profile = job_settings.profile
        if (
            profile == "autoclip"
            and job_settings.autoclip.get("vo")
            and job_settings.autoclip.get("vo_engine", "kokoro") == "kokoro"
        ):
            # Optional voice dependency: best effort. Without it the clips ship without VO.
            v_ok, v_err = _ensure_group_deps(
                "voice", ".voice_deps_synced", False, emit, "Installing the local voice library (one-time setup)…"
            )
            if not v_ok:
                emit("env", -1, f"voice library not installed, clips will ship without voiceover: {v_err}")
        results = queue.run_stages(job, _stages(profile) if profile != "default" else _stages(), emit)
    except queue.StageError as err:
        _emit_result(jsonl, {"ok": False, "job_id": job.id, "error": str(err)})
        return 1
    except Exception as err:  # noqa: BLE001 — a stage crash must still emit a result event
        # A stage's underlying dependency (whisperX/huggingface_hub during
        # model load, ffmpeg, torch, …) can raise its own exception type
        # instead of queue.StageError. Previously that escaped this
        # function uncaught, killed the sidecar with a bare traceback, and
        # left main.rs/App.tsx with no "result" event to show — just the
        # generic "pipeline exited unexpectedly" banner while the UI was
        # still on the last progress message. run_stages() already recorded
        # stage attribution before re-raising (mark_stage + set_job_status),
        # so read that back: it names the stage that died, which a bare
        # repr(err) does not.
        failed_job = queue.get_job(job.id)
        error = failed_job.error if failed_job and failed_job.error else repr(err)
        _emit_result(jsonl, {"ok": False, "job_id": job.id, "error": error})
        return 1
    summary = {
        "ok": True,
        "job_id": job.id,
        "stages": list(results.keys()),
        "title": results.get("ingest", {}).get("title"),
        "heatmap_segments": len(results.get("ingest", {}).get("heatmap") or []),
    }
    _emit_result(jsonl, summary)
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    for job in queue.list_jobs():
        stages = queue.stage_statuses(job.id)
        done = sum(1 for s in stages.values() if s == "done")
        print(f"{job.id}  {job.status:<8} {done} stage(s) done  {job.title or job.source}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    """Per-clip editing verbs. All output is JSON on stdout for the app."""
    from pathlib import Path

    from .edits import render_clip as rc
    from .edits import store, visuals

    job = queue.get_job(args.job_id)
    if job is None:
        print(json.dumps({"ok": False, "error": f"no job {args.job_id}"}))
        return 2
    job_dir = Path(job.dir)

    if args.edit_cmd == "context":
        context = rc.context_for_clip(job_dir, args.clip)
        if getattr(args, "render_sha256", False) and context["render_current"]:
            from .render.evidence import file_sha256

            try:
                context["render_sha256"] = file_sha256(Path(context["rendered_path"]))
            except OSError:
                context["render_current"] = False
        print(json.dumps({"ok": True, **context}))
        return 0

    if args.edit_cmd == "suggest-visuals":
        score = queue.read_json_compat(job_dir / "score.json")["data"]
        clip = score["clips"][args.clip]
        edit = store.edit_for_clip(job_dir, args.clip, clip)
        # plan against OUTPUT-time words = current bounds without dead-space
        # (suggestions land on the source-bounds timeline the UI shows)
        diarize = queue.read_json_compat(job_dir / "diarize.json")["data"]
        words = [
            {"word": w["word"], "start": w["start"] - edit.start, "end": w["end"] - edit.start}
            for seg in diarize["segments"]
            for w in seg.get("words", [])
            if edit.start <= w["start"] < edit.end
        ]
        settings = config.Settings.from_json(json.loads(job.settings_json))
        try:
            suggestions = visuals.suggest(job_dir, words, settings.llm_mode, prefer=args.prefer)
        except Exception as err:  # noqa: BLE001 — surface, don't crash the app
            print(json.dumps({"ok": False, "error": str(err)}))
            return 1
        current = store.edit_for_clip(job_dir, args.clip, clip)
        known = {o.id for o in current.overlays}
        current.overlays.extend(o for o in suggestions if o.id not in known)
        store.save_one(job_dir, args.clip, current)
        print(json.dumps({"ok": True, "edit": current.to_json()}))
        return 0

    if args.edit_cmd == "render-clip":
        emit = _progress_printer(args.jsonl)
        try:
            entry = rc.render_clip_edit(job_dir, args.clip, lambda f, m: emit("render", f, m))
        except Exception as err:  # noqa: BLE001
            _emit_result(args.jsonl, {"ok": False, "error": str(err)})
            return 1
        _emit_result(args.jsonl, {"ok": True, "output": entry})
        return 0

    if args.edit_cmd == "audio-suggest":
        try:
            suggestions = rc.suggest_audio_for_clip(job_dir, args.clip)
        except Exception as err:  # noqa: BLE001 — surface, don't crash the app
            print(json.dumps({"ok": False, "error": str(err)}))
            return 1
        print(json.dumps({"ok": True, "audio": [a.to_json() for a in suggestions]}))
        return 0
    return 2


def cmd_ig(args: argparse.Namespace) -> int:
    if not _net_ready(args):
        return 1
    from .insights import calibration, instagram

    if args.ig_cmd == "connect":
        import getpass
        import logging
        import warnings

        # HTTP client diagnostics can include the provider's request URL.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                secret = getpass.getpass("App Secret: ") if sys.stdin.isatty() else sys.stdin.read()
            if not secret.strip():
                print("Enter your Meta app secret.", file=sys.stderr)
                return 1
            instagram.connect(args.app_id, secret)
        except (Exception, KeyboardInterrupt):
            print("Could not connect to Instagram. Check your Meta app details and try again.", file=sys.stderr)
            return 1
        print("Connected to Instagram.")
        return 0

    # App-facing commands: exactly one JSON line on stdout (the shell's
    # ig_tool parses the last JSON line, same contract as edit_tool).
    if args.ig_cmd == "sync":
        summary = calibration.sync()
        print(json.dumps(summary))
        return 0 if summary.get("ok") else 1

    if args.ig_cmd == "overview":
        print(json.dumps(calibration.overview()))
        return 0

    if args.ig_cmd == "link":
        job = queue.get_job(args.job_id)
        if job is None:
            print(json.dumps({"ok": False, "error": f"no job {args.job_id}"}))
            return 2
        score_data = queue.read_checkpoint(job, "score", 1)
        if not score_data:
            print(json.dumps({"ok": False, "error": "job has no score checkpoint"}))
            return 2
        clips = score_data["clips"]
        if not 0 <= args.clip < len(clips):
            print(json.dumps({"ok": False, "error": f"clip index out of range (0..{len(clips) - 1})"}))
            return 2
        calibration.link_clip(
            args.job_id, args.clip, args.media_id, clips[args.clip],
            link_source=args.source,
            config_version=score_data.get("scoring_config_version", 1),
        )
        print(json.dumps({"ok": True, "linked": {"job_id": args.job_id, "clip": args.clip, "media_id": args.media_id}}))
        return 0

    if args.ig_cmd == "unlink":
        removed = calibration.unlink(args.media_id)
        print(json.dumps({"ok": True, "removed": removed}))
        return 0

    if args.ig_cmd == "reject":
        calibration.reject_match(args.media_id, args.job_id, args.clip)
        print(json.dumps({"ok": True}))
        return 0

    # Human/legacy commands.
    conn = instagram.load_connection()
    if args.ig_cmd in ("media", "pull") and conn is None:
        print("Not connected. Run: publikclip ig connect --app-id ...", file=sys.stderr)
        return 2
    if conn is not None:
        conn = instagram.refresh_if_needed(conn)

    if args.ig_cmd == "media":
        for m in instagram.recent_media(conn):
            if m.get("media_product_type") == "REELS" or m.get("media_type") == "VIDEO":
                caption = (m.get("caption") or "")[:60].replace("\n", " ")
                print(f"{m['id']}  {m.get('timestamp', '')[:10]}  {caption}")
        return 0

    if args.ig_cmd == "pull":
        rows = calibration.tracked()
        if not rows:
            print("No linked clips yet. Post an exported clip, then: publikclip ig link ...")
            return 0
        for row in rows:
            if not row["ig_media_id"]:
                continue
            try:
                metrics = instagram.media_insights(conn, row["ig_media_id"])
            except instagram.IgError as err:
                print(f"{row['ig_media_id']}: {err}", file=sys.stderr)
                continue
            calibration.store_metrics(row["ig_media_id"], metrics)
            views = metrics.get("views")
            watch = metrics.get("ig_reels_avg_watch_time")
            print(
                f"{row['ig_media_id']}  score {row['score']:.0f} → views {views}, "
                f"avg watch {round(watch / 1000, 1) if watch else '?'}s"
            )
        return 0

    if args.ig_cmd == "report":
        print(json.dumps(calibration.report(args.metric), indent=2))
        return 0
    return 2


def cmd_context(args: argparse.Namespace) -> int:
    """Private business context commands (list / read / refresh / remove / clear)."""
    if args.context_cmd in ("read", "refresh"):
        ok, err = _ensure_net_deps(args.jsonl, _progress_printer(args.jsonl))
        if not ok:
            print(json.dumps({"ok": False, "code": "deps_failed", "error": err or "Could not install network dependencies."}))
            return 1

    from . import context as ctx_mod

    if args.context_cmd == "list":
        print(json.dumps(ctx_mod.list_sources()))
        return 0
    if args.context_cmd == "read":
        res = ctx_mod.read_source(
            args.source,
            platform=args.platform,
            llm_mode=args.llm or "publik",
            force=bool(args.force),
        )
        print(json.dumps(res))
        return 0
    if args.context_cmd == "refresh":
        res = ctx_mod.refresh_source(
            args.source_id,
            llm_mode=args.llm or "publik",
            force=bool(args.force),
        )
        print(json.dumps(res))
        return 0
    if args.context_cmd == "remove":
        print(json.dumps(ctx_mod.remove_source(args.source_id)))
        return 0
    if args.context_cmd == "clear":
        print(json.dumps(ctx_mod.clear_context()))
        return 0
    print(json.dumps({"ok": False, "error": f"Unknown context command: {args.context_cmd}"}))
    return 1


def cmd_audio(args: argparse.Namespace) -> int:
    """Local music/SFX library — local import + CC-licensed online sources.
    import/remove/tag/fetch are always JSON (edit_tool's convention);
    list/search default to human-readable lines, --json switches them
    over for the app."""
    if not _net_ready(args):
        return 1
    from dataclasses import asdict

    from .audio_library import library
    from .audio_library.sources import MissingKeyError
    from .audio_library.sources.registry import SOURCES

    if args.audio_cmd == "import":
        items = library.import_paths(args.paths, kind=args.kind)
        print(json.dumps({"ok": True, "items": [i.to_json() for i in items]}))
        return 0

    if args.audio_cmd == "list":
        items = library.list_items(kind=args.kind, query=args.query)
        if args.json:
            print(json.dumps({"ok": True, "items": [i.to_json() for i in items]}))
        else:
            for i in items:
                bpm = f"{i.bpm:.0f}bpm" if i.bpm else "-"
                print(
                    f"{i.id}  {i.kind:<5} {i.duration:6.1f}s {bpm:>7}  "
                    f"{i.licence or 'local':<10} {i.name}  [{', '.join(i.tags)}]"
                )
        return 0

    if args.audio_cmd == "remove":
        removed = library.remove_item(args.item_id)
        print(json.dumps({"ok": removed}))
        return 0 if removed else 2

    if args.audio_cmd == "tag":
        item = library.update_tags(args.item_id, args.tags)
        if item is None:
            print(json.dumps({"ok": False, "error": f"no item {args.item_id}"}))
            return 2
        print(json.dumps({"ok": True, "item": item.to_json()}))
        return 0

    if args.audio_cmd == "search":
        source_names = list(SOURCES) if args.source == "all" else [args.source]
        max_duration = args.max_duration
        # Freesound has no sound-effect facet to filter on server-side — a
        # short default cap keeps --kind sfx results actually sfx-shaped.
        if max_duration is None and args.kind == "sfx":
            max_duration = 20.0
        results = []
        errors = []
        for name in source_names:
            try:
                results.extend(
                    SOURCES[name].search(
                        args.query, kind=args.kind,
                        max_duration=max_duration, allow_attribution=args.allow_attribution,
                    )
                )
            except MissingKeyError as err:
                errors.append(str(err))
        if errors and not results:
            message = "; ".join(errors)
            if args.json:
                print(json.dumps({"ok": False, "error": message}))
            else:
                print(message, file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"ok": True, "results": [asdict(r) for r in results]}))
        else:
            for r in results:
                print(
                    f"{r.source:<9} {r.source_id:<10} {r.duration:6.1f}s  "
                    f"{r.licence:<10} {r.name}  ({r.attribution})"
                )
        return 0

    if args.audio_cmd == "fetch":
        mod = SOURCES.get(args.source)
        if mod is None:
            print(json.dumps({"ok": False, "error": f"unknown source {args.source!r}"}))
            return 2
        try:
            result = mod.get(args.source_id)
        except MissingKeyError as err:
            print(json.dumps({"ok": False, "error": str(err)}))
            return 2
        if result is None:
            print(json.dumps({"ok": False, "error": f"{args.source} {args.source_id} not found, or its licence isn't CC0/CC-BY"}))
            return 2
        item = mod.download(result)
        print(json.dumps({"ok": True, "item": item.to_json()}))
        return 0

    if args.audio_cmd == "bootstrap":
        from .audio_library import starter_pack

        emit = _progress_printer(args.jsonl)
        try:
            items = starter_pack.bootstrap(lambda f, m: emit("bootstrap", f, m))
        except Exception as err:  # noqa: BLE001 - the app waits for this end
            _emit_result(args.jsonl, {"stage": "bootstrap", "ok": False, "error": queue.describe_error(err)})
            return 1
        _emit_result(args.jsonl, {"stage": "bootstrap", "ok": True, "items": [i.to_json() for i in items]})
        return 0
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="publikclip")
    parser.add_argument("--jsonl", action="store_true", help="machine-readable progress on stdout")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="process a YouTube URL or local video file")
    p_run.add_argument("source")
    p_run.add_argument("--llm", choices=["publik", "gemini", "ollama", "claude", "gemini-cli"], default=None)
    p_run.add_argument("--captions", default=None, help="caption preset name")
    p_run.add_argument("--camera", choices=["cut", "pan", "locked"], default=None)
    p_run.add_argument("--profile", choices=["default", "autoclip"], default=None,
                       help="autoclip: hook rules, length buckets, originality layer, loop ending, pre-publish score")
    p_run.add_argument("--autoclip-config", default=None, help="JSON file of autoclip profile options")
    p_run.add_argument("--length-bucket", choices=["auto", "15-25", "25-45", "45-75"], default=None)
    p_run.add_argument("--max-length", type=float, default=None, help="hard cap in seconds (autoclip)")
    p_run.add_argument("--rotation-offset", type=int, default=None, help="clips already made, continues the style rotation")
    p_run.add_argument("--vo", action="store_true", help="autoclip: commentary voiceover (off by default; needs the voice dependency group)")
    p_run.add_argument("--vo-engine", choices=["kokoro", "system"], default=None)
    p_run.add_argument("--headline-optional", action="store_true", help="autoclip: if no clip passes, keep the best headline_none-only clips without a headline (app default)")
    p_run.add_argument("--moment-hints", default=None, help="JSON file of research moment hints (object with moment_hints and reference_hooks, or a bare list)")
    p_run.set_defaults(fn=cmd_run)

    p_resume = sub.add_parser("resume", help="resume a job from its checkpoints")
    p_resume.add_argument("job_id")
    p_resume.add_argument("--llm", choices=["publik", "gemini", "ollama", "claude", "gemini-cli"], default=None)
    p_resume.add_argument("--captions", default=None, help="caption preset name")
    p_resume.add_argument("--camera", choices=["cut", "pan", "locked"], default=None)
    p_resume.add_argument("--profile", choices=["default", "autoclip"], default=None,
                       help="autoclip: hook rules, length buckets, originality layer, loop ending, pre-publish score")
    p_resume.add_argument("--autoclip-config", default=None, help="JSON file of autoclip profile options")
    p_resume.add_argument("--length-bucket", choices=["auto", "15-25", "25-45", "45-75"], default=None)
    p_resume.add_argument("--max-length", type=float, default=None, help="hard cap in seconds (autoclip)")
    p_resume.add_argument("--rotation-offset", type=int, default=None, help="clips already made, continues the style rotation")
    p_resume.add_argument("--vo", action="store_true", help="autoclip: commentary voiceover (off by default; needs the voice dependency group)")
    p_resume.add_argument("--vo-engine", choices=["kokoro", "system"], default=None)
    p_resume.add_argument("--headline-optional", action="store_true", help="autoclip: if no clip passes, keep the best headline_none-only clips without a headline (app default)")
    p_resume.add_argument("--moment-hints", default=None, help="JSON file of research moment hints (object with moment_hints and reference_hooks, or a bare list)")
    p_resume.set_defaults(fn=cmd_resume)

    p_jobs = sub.add_parser("jobs", help="list jobs")
    p_jobs.set_defaults(fn=cmd_jobs)

    p_edit = sub.add_parser("edit", help="per-clip editing (context / visuals / render)")
    edit_sub = p_edit.add_subparsers(dest="edit_cmd", required=True)
    p_ctx = edit_sub.add_parser("context")
    p_ctx.add_argument("job_id")
    p_ctx.add_argument("clip", type=int)
    p_ctx.add_argument("--render-sha256", action="store_true")
    p_sv = edit_sub.add_parser("suggest-visuals")
    p_sv.add_argument("job_id")
    p_sv.add_argument("clip", type=int)
    p_sv.add_argument("--prefer", choices=["pexels", "gemini"], default="pexels")
    p_rcl = edit_sub.add_parser("render-clip")
    p_rcl.add_argument("job_id")
    p_rcl.add_argument("clip", type=int)
    p_as = edit_sub.add_parser("audio-suggest", help="suggest music/sfx for a clip (prints JSON, does not save)")
    p_as.add_argument("job_id")
    p_as.add_argument("clip", type=int)
    p_edit.set_defaults(fn=cmd_edit)

    p_ig = sub.add_parser("ig", help="Instagram feedback loop (your own Meta app)")
    ig_sub = p_ig.add_subparsers(dest="ig_cmd", required=True)
    p_connect = ig_sub.add_parser("connect", help="OAuth against your own Meta app")
    p_connect.add_argument("--app-id", required=True)
    p_connect.epilog = "Enter the app secret at the prompt or provide it on standard input."
    ig_sub.add_parser("sync", help="one sync pass: media + thumbnails + insights ladder + auto-fit (JSON)")
    ig_sub.add_parser("overview", help="everything the Loop screen renders (JSON)")
    ig_sub.add_parser("media", help="list your recent Reels to link against")
    p_link = ig_sub.add_parser("link", help="link a rendered clip to a posted Reel (JSON)")
    p_link.add_argument("job_id")
    p_link.add_argument("clip", type=int)
    p_link.add_argument("media_id")
    p_link.add_argument("--source", default="manual", choices=["manual", "match_confirmed"])
    p_unlink = ig_sub.add_parser("unlink", help="remove a clip↔Reel link (JSON)")
    p_unlink.add_argument("media_id")
    p_reject = ig_sub.add_parser("reject", help="'not this' — never suggest this pair again (JSON)")
    p_reject.add_argument("media_id")
    p_reject.add_argument("job_id")
    p_reject.add_argument("clip", type=int)
    ig_sub.add_parser("pull", help="fetch metrics for every linked clip")
    p_report = ig_sub.add_parser("report", help="score-vs-outcome calibration report")
    p_report.add_argument("--metric", default="views")
    p_ig.set_defaults(fn=cmd_ig)

    p_audio = sub.add_parser("audio", help="local music/SFX library")
    audio_sub = p_audio.add_subparsers(dest="audio_cmd", required=True)

    p_a_import = audio_sub.add_parser("import", help="import local files or folders")
    p_a_import.add_argument("paths", nargs="+")
    p_a_import.add_argument("--kind", choices=["auto", "music", "sfx"], default="auto")

    p_a_list = audio_sub.add_parser("list", help="list library items")
    p_a_list.add_argument("--kind", choices=["music", "sfx"], default=None)
    p_a_list.add_argument("--query", default=None)
    p_a_list.add_argument("--json", action="store_true")

    p_a_remove = audio_sub.add_parser("remove", help="remove a library item")
    p_a_remove.add_argument("item_id")

    p_a_tag = audio_sub.add_parser("tag", help="set an item's tags")
    p_a_tag.add_argument("item_id")
    p_a_tag.add_argument("tags", nargs="+")

    p_a_search = audio_sub.add_parser("search", help="search CC-licensed online sources")
    p_a_search.add_argument("query")
    p_a_search.add_argument("--source", choices=["freesound", "jamendo", "all"], default="all")
    p_a_search.add_argument("--kind", choices=["music", "sfx"], default="music")
    p_a_search.add_argument("--max-duration", type=float, default=None)
    p_a_search.add_argument("--allow-attribution", action="store_true")
    p_a_search.add_argument("--json", action="store_true")

    p_a_fetch = audio_sub.add_parser("fetch", help="download one known online item by id")
    p_a_fetch.add_argument("source", choices=["freesound", "jamendo"])
    p_a_fetch.add_argument("source_id")

    audio_sub.add_parser("bootstrap", help="fetch a curated CC0 starter pack (music + sfx)")

    p_audio.set_defaults(fn=cmd_audio)

    p_ctx_biz = sub.add_parser("context", help="private business context (website and social profiles)")
    ctx_sub = p_ctx_biz.add_subparsers(dest="context_cmd", required=True)
    ctx_sub.add_parser("list", help="list saved business context sources (JSON)")

    p_ctx_read = ctx_sub.add_parser("read", help="read and save a website or social profile (JSON)")
    p_ctx_read.add_argument("source", help="website URL, profile link, or @handle")
    p_ctx_read.add_argument("--platform", choices=["instagram", "tiktok", "youtube"], default=None)
    p_ctx_read.add_argument("--llm", default="publik", help="active AI engine")
    p_ctx_read.add_argument("--force", action="store_true", help="ignore 7-day reuse cache")

    p_ctx_ref = ctx_sub.add_parser("refresh", help="re-read an existing saved source (JSON)")
    p_ctx_ref.add_argument("--id", dest="source_id", required=True)
    p_ctx_ref.add_argument("--llm", default="publik", help="active AI engine")
    p_ctx_ref.add_argument("--force", action="store_true", help="ignore 7-day reuse cache")

    p_ctx_rm = ctx_sub.add_parser("remove", help="delete a saved source immediately (JSON)")
    p_ctx_rm.add_argument("--id", dest="source_id", required=True)

    ctx_sub.add_parser("clear", help="clear all saved business context sources (JSON)")
    p_ctx_biz.set_defaults(fn=cmd_context)

    raw_args = sys.argv[1:] if argv is None else argv
    ig_args = raw_args[1:] if raw_args[:1] == ["--jsonl"] else raw_args
    if ig_args[:2] == ["ig", "connect"] and any(
        arg == "--app-secret" or arg.startswith("--app-secret=") for arg in ig_args[2:]
    ):
        print("Enter the Meta app secret at the hidden prompt or on standard input.", file=sys.stderr)
        return 2
    args = parser.parse_args(raw_args)
    _compat.neutralize_broken_lazy_modules()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
