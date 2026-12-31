"""autoclip command line. Every stage is a subcommand, idempotent, safe to re-run."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, db, winprocess
from .config import Config, iso, load, log_event


def _stage(cfg: Config, module: str, func: str):
    try:
        return getattr(importlib.import_module(module), func)
    except (ImportError, AttributeError) as e:
        print(f"error: {module}.{func} is not available yet ({e})", file=sys.stderr)
        log_event(cfg, "cli", "error", f"{module}.{func} unavailable", error=repr(e))
        return None


def cmd_init(cfg: Config, a: argparse.Namespace) -> int:
    cfg.ensure_dirs()
    db.connect(cfg).close()
    example = Path(__file__).resolve().parents[2] / "accounts.yaml.example"
    if not cfg.accounts_file.exists() and example.exists():
        shutil.copy(example, cfg.accounts_file)
        print(f"created {cfg.accounts_file} from the example: edit it, then create accounts")
    print(f"home: {cfg.home}")
    return 0


def cmd_scout(cfg: Config, a: argparse.Namespace) -> int:
    run = _stage(cfg, "autoclip.scout", "run")
    if run is None:
        return 2
    if getattr(a, "sources", None):  # --sources a,b: read only these marketplaces this time (settings.sources is not edited)
        import dataclasses

        cfg = dataclasses.replace(cfg, settings={**(cfg.settings or {}), "sources": a.sources})
    with closing(db.connect(cfg)) as conn:
        found = run(conn, cfg, stamp_success=True)
    print(f"scouted {len(found or [])} campaign(s)")
    return cmd_report(cfg, a) if a.report else 0


def _print_campaign(i: int, score: float, status: str, c: Any, lane: str = "", mult: float = 1.0) -> None:
    tag = f"[{lane}] " if lane else ""
    shown = f"{score:8.2f}" if abs(mult - 1.0) < 1e-9 else f"score {score:.2f} (learned x{mult:.2f} = {score * mult:.2f})"
    print(f"{i:>2}. {shown}  {tag}[{status}] {c.get('source','?')}: {c.get('title','')[:60]}")
    print(f"      {c.get('url','')}")
    factors = c.get("score_factors") or {}
    if factors:
        print("      " + "  ".join(f"{k}={v:.3g}" if isinstance(v, (int, float)) else f"{k}={v}"
                                   for k, v in factors.items()))


def _learned_mult(conn: Any, cfg: Config, c: Any) -> float:
    try:
        from . import learn

        return learn.campaign_multiplier(conn, c, cfg)
    except Exception:  # noqa: BLE001
        return 1.0


def cmd_report(cfg: Config, a: argparse.Namespace) -> int:
    """Top 10 in the picker's per-lane work order (same function the loop uses); --all shows the global score ranking."""
    with closing(db.connect(cfg)) as conn:
        if getattr(a, "all", False):
            rows = conn.execute("SELECT id, status, score, json FROM campaigns ORDER BY score DESC LIMIT 10").fetchall()
            if not rows:
                print("no campaigns yet (run `autoclip scout`)")
                return 0
            for i, r in enumerate(rows, 1):
                cj = json.loads(r["json"])
                mult = 1.0
                try:
                    from .types import Campaign

                    mult = _learned_mult(conn, cfg, Campaign.from_dict({**cj, "score": r["score"]}))
                except Exception:  # noqa: BLE001
                    pass
                _print_campaign(i, r["score"], r["status"], cj, "", mult)
            return 0
        from . import loop

        if not conn.execute("SELECT 1 FROM campaigns LIMIT 1").fetchone():
            print("no campaigns yet (run `autoclip scout`)")
            return 0
        order, note = loop.report_order(conn, cfg)
        print("work order, as the picker ranks it (lanes interleaved)" + (f" {note}" if note else "") + ":")
        if not order:
            print("  no live campaign fits an account lane (use `autoclip report --all` for the global view)")
            return 0
        for i, (lane, _rank, c) in enumerate(order[:10], 1):
            _print_campaign(i, c.score, c.status, json.loads(c.to_json()), lane, _learned_mult(conn, cfg, c))
        return 0


def cmd_join(cfg: Config, a: argparse.Namespace) -> int:
    """Join a picked campaign through the owner's logged-in marketplace profile (click only), then read footage links."""
    from . import loop

    with closing(db.connect(cfg)) as conn:
        out = loop.join_stage(conn, cfg, a.campaign_id, owner_joined=getattr(a, "owner_joined", False))
    print(json.dumps(out, default=str))
    return 0 if out.get("status") in ("joined", "already_joined", "not_needed", "needs_owner_join") else 1


def cmd_source(cfg: Config, a: argparse.Namespace) -> int:
    """Check, add, list, or remove user-added source links (including Twitch and Kick channels/VODs) (TV9)."""
    from . import appbridge, fetch, vod

    scmd = getattr(a, "scmd", "")
    as_json = bool(getattr(a, "json", False))
    if scmd == "check":
        res = vod.check_source_url(a.url)
        if as_json:
            print(json.dumps(res.to_dict(), ensure_ascii=False))
        else:
            tag = "OK" if res.ok else f"UNUSABLE ({res.code})"
            print(f"{tag}: {res.reason}")
            if res.canonical_url:
                print(f"  url: {res.canonical_url}")
        return 0 if res.ok else 1
    if scmd == "add":
        if getattr(a, "no_check", False):
            canon = vod.canonical_url(a.url) or a.url.strip()
            cfg.home.mkdir(parents=True, exist_ok=True)
            updated = appbridge.yaml_update_allowed_sources(cfg.accounts_file, a.campaign_id, add_url=canon)
            payload = {"ok": True, "campaign_id": a.campaign_id, "url": canon, "sources": updated}
            if as_json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(f"added {canon} to {a.campaign_id} (check skipped)")
            return 0
        res = vod.check_source_url(a.url)
        if not res.ok:
            if as_json:
                print(json.dumps({"ok": False, "campaign_id": a.campaign_id, "check": res.to_dict()}, ensure_ascii=False))
            else:
                print(f"cannot add source ({res.code}): {res.reason}")
            return 1
        cfg.home.mkdir(parents=True, exist_ok=True)
        updated = appbridge.yaml_update_allowed_sources(cfg.accounts_file, a.campaign_id, add_url=res.canonical_url)
        payload = {"ok": True, "campaign_id": a.campaign_id, "url": res.canonical_url,
                   "sources": updated, "check": res.to_dict()}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"added {res.canonical_url} to {a.campaign_id}: {res.reason}")
        return 0
    if scmd == "list":
        with closing(db.connect(cfg)) as conn:
            camp = db.get_campaign(conn, a.campaign_id)
        camp_urls = list(camp.source_footage_urls or []) if camp else []
        user_urls = fetch._user_added_sources(cfg, a.campaign_id)
        if as_json:
            print(json.dumps({"campaign_id": a.campaign_id, "campaign_sources": camp_urls, "user_sources": user_urls},
                             ensure_ascii=False))
        else:
            for u in camp_urls:
                print(f"[campaign] {u}")
            for u in user_urls:
                print(f"[user]     {u}")
            if not camp_urls and not user_urls:
                print(f"no sources for {a.campaign_id}")
        return 0
    if scmd == "remove":
        canon = vod.canonical_url(a.url) or a.url.strip()
        cfg.home.mkdir(parents=True, exist_ok=True)
        updated = appbridge.yaml_update_allowed_sources(cfg.accounts_file, a.campaign_id, remove_url=a.url)
        if canon != a.url.strip():
            updated = appbridge.yaml_update_allowed_sources(cfg.accounts_file, a.campaign_id, remove_url=canon)
        if as_json:
            print(json.dumps({"ok": True, "campaign_id": a.campaign_id, "url": canon, "sources": updated},
                             ensure_ascii=False))
        else:
            print(f"removed {canon} from {a.campaign_id}")
        return 0
    return 1


def cmd_fetch(cfg: Config, a: argparse.Namespace) -> int:
    run = _stage(cfg, "autoclip.fetch", "run")
    if run is None:
        return 2
    with closing(db.connect(cfg)) as conn:
        srcs = run(conn, cfg, a.campaign_id) or []
        for s in srcs:
            db.save_source(conn, s)
            print(f"{s.sha256[:12]}  {s.path}")
    print(f"{len(srcs)} source(s)")
    return 0


def cmd_clip(cfg: Config, a: argparse.Namespace) -> int:
    run = _stage(cfg, "autoclip.clip", "run")
    if run is None:
        return 2
    with closing(db.connect(cfg)) as conn:
        camp = db.get_campaign(conn, a.campaign_id)
        if camp is None:
            print(f"unknown campaign {a.campaign_id}", file=sys.stderr)
            return 1
        from .types import Source

        total = 0
        for s in conn.execute("SELECT * FROM sources WHERE campaign_id=?", (a.campaign_id,)).fetchall():
            if (db.kv_get(conn, f"nospeech:{s['sha256']}") is not None or
                    db.kv_get(conn, f"noclip:{s['sha256']}") is not None) and not Path(s["path"]).exists():
                continue  # no speech, and the janitor already deleted the footage: nothing to clip
            recs = run(conn, cfg, Source(a.campaign_id, s["path"], s["sha256"]), camp) or []
            for r in recs:
                db.save_clip(conn, r)
            db.kv_set(conn, f"clipped:{s['sha256']}", len(recs))
            total += len(recs)
    print(f"{total} clip(s)")
    return 0


def cmd_clean(cfg: Config, a: argparse.Namespace) -> int:
    """Delete finished footage, clips, work dirs and old publikclip jobs (autoclip.janitor). --dry-run only lists."""
    from . import janitor

    conn = db.connect(cfg)
    try:
        dry = bool(getattr(a, "dry_run", False))
        res = janitor.sweep(conn, cfg, dry_run=dry)
    finally:
        conn.close()
    verb = "would delete" if dry else "deleted"
    print(f"{verb} {len(res['deleted'])} files, freed {res['freed_bytes'] / 1e9:.1f} GB")
    for e in res["errors"]:
        print(f"error: {e}")
    return 0


def cmd_post(cfg: Config, a: argparse.Namespace) -> int:
    from . import loop

    with closing(db.connect(cfg)) as conn:
        for r in loop.post_stage(conn, cfg, account_id=a.account, clip_id=a.clip, dry_run=a.dry_run):
            print(json.dumps(r, default=str))
    return 0


def cmd_submit(cfg: Config, a: argparse.Namespace) -> int:
    from . import loop

    with closing(db.connect(cfg)) as conn:
        res = loop.submit_stage(conn, cfg, post_id=a.post)
    for r in res:
        print(json.dumps(r, default=str))
    if not res:
        print("nothing to submit")
    return 0


def cmd_track(cfg: Config, a: argparse.Namespace) -> int:
    from . import track

    with closing(db.connect(cfg)) as conn:
        print(json.dumps(track.run(conn, cfg), default=str, indent=2))
    return 0


def cmd_loop(cfg: Config, a: argparse.Namespace) -> int:
    """`autoclip loop`: a small supervisor that runs `loop-worker` and restarts it on new code (autoclip.selfupdate).
    --once (a single pass) runs the worker in this process, with no update check."""
    winprocess.normal_priority()  # PT3: everything the bot starts inherits it
    explicit_home = getattr(a, "home", None)
    home = str(cfg.home.expanduser().resolve())
    if explicit_home or os.name == "nt":
        os.environ["AUTOCLIP_HOME"] = home
    if a.once:
        return cmd_loop_worker(cfg, a)
    from . import selfupdate

    flags: list[str] = []
    if explicit_home or os.name == "nt":
        flags += ["--home", home]
    if a.max_ticks is not None:
        flags += ["--max-ticks", str(a.max_ticks)]
    if os.name == "nt":
        from . import remote

        (cfg.home / remote.BOT_STOPPED_FILE).unlink(missing_ok=True)
    if not explicit_home or not Path(explicit_home).is_absolute():
        from . import appbridge

        with appbridge.record_loop(cfg):
            return selfupdate.supervise(flags, cfg=cfg)
    return selfupdate.supervise(flags, cfg=cfg)


def cmd_loop_worker(cfg: Config, a: argparse.Namespace) -> int:
    explicit_home = getattr(a, "home", None)
    if not explicit_home or not Path(explicit_home).is_absolute():
        # A supervisor already running before an update can still spawn without --home.
        from . import appbridge

        with appbridge.record_loop(cfg):
            return _run_loop_worker(cfg, a)
    return _run_loop_worker(cfg, a)


def _run_loop_worker(cfg: Config, a: argparse.Namespace) -> int:
    winprocess.normal_priority()  # PT3: also under a supervisor that was started before this rule
    try:  # pull promoted fixes before anything else is imported, so the whole process runs the new code
        from . import selfheal

        conn = db.connect(cfg)
        try:
            selfheal.sync_repos(cfg, conn)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001  (self-heal must never stop the loop from starting)
        log_event(cfg, "cli", "error", "selfheal sync failed", error=repr(e))
    from . import loop

    return loop.run(cfg, once=a.once, max_ticks=a.max_ticks)


def cmd_reclip(cfg: Config, a: argparse.Namespace) -> int:
    """Re-render a campaign's not-yet-posted clips: drop its ready and excluded clips (and files), then clear the
    kv markers of every source whose footage still exists so the loop clips it again. Run with the loop stopped."""
    from . import loop

    lock = loop.LoopLock(cfg.home / "loop.lock")
    if not lock.acquire():
        print("error: autoclip loop is running (loop.lock held). Stop the loop, then run reclip again.", file=sys.stderr)
        return 2
    lock.release()
    dry = bool(getattr(a, "dry_run", False))
    cid = a.campaign_id
    conn = db.connect(cfg)
    try:
        if db.get_campaign(conn, cid) is None:
            print(f"unknown campaign {cid}", file=sys.stderr)
            return 1
        verb = "would " if dry else ""
        removed: list[str] = []
        for r in conn.execute("SELECT id, path, status FROM clips WHERE campaign_id=? ORDER BY created_at, id",
                              (cid,)).fetchall():
            n_posts = conn.execute("SELECT COUNT(*) n FROM posts WHERE clip_id=?", (r["id"],)).fetchone()["n"]
            if r["status"] not in ("ready", "excluded") or n_posts:
                print(f"keep clip {r['id']} ({r['status']}{', has a post' if n_posts else ''})")
                continue
            from .post.cover import cover_path_for

            files = ([Path(r["path"]), Path(r["path"]).with_suffix(".evidence.json"), cover_path_for(r["path"])]
                     if r["path"] else [])
            for f in files:
                if not f.exists():
                    continue
                print(f"{verb}delete file {f}")
                if not dry:
                    try:
                        f.unlink()
                    except OSError as e:
                        print(f"error: could not delete {f}: {e}", file=sys.stderr)
            print(f"{verb}remove clip {r['id']} ({r['status']})")
            removed.append(r["id"])
        if not dry:
            conn.executemany("DELETE FROM clips WHERE id=?", [(i,) for i in removed])
            conn.executemany("DELETE FROM kv WHERE key=?", [(f"{db.CLIP_HOLD_PREFIX}{i}",) for i in removed])
            conn.commit()
        gone = set(removed)
        requeued = 0
        for s in conn.execute("SELECT sha256, path FROM sources WHERE campaign_id=?", (cid,)).fetchall():
            sha = s["sha256"]
            left = [x["id"] for x in conn.execute("SELECT id FROM clips WHERE source_sha256=? AND campaign_id=?",
                                                  (sha, cid)).fetchall() if x["id"] not in gone]
            if left:
                print(f"keep source {sha[:12]} ({len(left)} clip(s) remain)")
                continue
            if not (s["path"] and Path(s["path"]).exists()):
                print(f"source {sha[:12]}: footage gone, cannot reclip")
                continue
            print(f"{verb}requeue source {sha[:12]} (clear clipped, noclip, nospeech, fail:clip)")
            if not dry:
                keys = [f"clipped:{sha}", f"noclip:{sha}", f"nospeech:{sha}", f"fail:clip:{sha}"]
                conn.executemany("DELETE FROM kv WHERE key=?", [(k,) for k in keys])
                conn.commit()
            requeued += 1
        print(f"reclip {cid}: removed {len(removed)} clips, requeued {requeued} sources" + (" (dry run)" if dry else ""))
        log_event(cfg, "cli", "info", "reclip", campaign=cid, dry_run=dry, clips=len(removed), sources=requeued)
    finally:
        conn.close()
    return 0


_FINISHED_UNPOSTED_POST_STATUSES = ("failed_safe", "failed")


def _resolve_clip(conn: Any, raw: str) -> tuple[Any | None, str | None]:
    """Resolve a full clip id or a unique prefix of at least 6 characters."""
    q = (raw or "").strip()
    if not q:
        return None, "no such clip"
    exact = conn.execute("SELECT id, campaign_id, path, status FROM clips WHERE id=?", (q,)).fetchone()
    if exact is not None:
        return exact, None
    if len(q) < 6:
        return None, "no such clip"
    rows = conn.execute(
        "SELECT id, campaign_id, path, status FROM clips WHERE substr(id, 1, ?) = ? ORDER BY id",
        (len(q), q),
    ).fetchall()
    if not rows:
        return None, "no such clip"
    if len(rows) > 1:
        return None, f"{len(rows)} clips match"
    return rows[0], None


def cmd_clip_hold(cfg: Config, a: argparse.Namespace) -> int:
    """Hold a ready clip back from posting by marking it excluded with a clip_hold:<id> kv entry."""
    from . import unpaid

    conn = db.connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row, err = _resolve_clip(conn, a.clip_id)
        if err is not None or row is None:
            conn.rollback()
            print(f"not held: {err or 'no such clip'}")
            return 1
        full_id = row["id"]
        campaign_id = row["campaign_id"] or ""
        uploading = row["status"] == "posting" and db.clip_upload_can_be_held(conn, full_id)
        if row["status"] not in ("ready", unpaid.STATUS) and not uploading:
            conn.rollback()
            print(f"not held: clip is {row['status']}")
            return 1
        marks = ",".join("?" * len(_FINISHED_UNPOSTED_POST_STATUSES))
        active_post = conn.execute(
            f"SELECT status FROM posts WHERE clip_id=? AND (status IS NULL OR status NOT IN ({marks})) "
            "ORDER BY id DESC LIMIT 1",
            (full_id, *_FINISHED_UNPOSTED_POST_STATUSES),
        ).fetchone()
        if active_post is not None and not uploading:
            conn.rollback()
            pstatus = active_post["status"] or "unknown"
            why = "already posted" if pstatus == "published" else f"post is {pstatus}"
            print(f"not held: {why}")
            return 1
        reason = a.reason or ""
        payload = json.dumps({"reason": reason, "ts": iso(), "by": "cli"})
        conn.execute("UPDATE clips SET status='excluded' WHERE id=? AND status IN ('ready', ?)", (full_id, unpaid.STATUS))
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"{db.CLIP_HOLD_PREFIX}{full_id}", payload),
        )
        conn.commit()
        camp = db.get_campaign(conn, campaign_id) if campaign_id else None
        label = (camp.title.strip() if camp and camp.title and camp.title.strip() else "") or campaign_id
        log_event(cfg, "loop", "info", "clip held", clip=full_id, campaign_id=campaign_id, reason=reason)
        from .janitor import HOLD_KEEP_H

        print(f"held {full_id} ({label}); file kept for {HOLD_KEEP_H} hours, then deleted")
        return 0
    finally:
        conn.close()


HOLD_NEW_REASON = "not checked yet: caption, title, hook and card against the clip"


def set_hold_new(conn: sqlite3.Connection, cfg: Config, state: str, reason: str = "") -> str | None:
    """Set or read the hold-new-clips flag in state.db; returns the hold reason or None."""
    if state == "on":
        db.kv_set(conn, db.HOLD_NEW_KEY, (reason or "").strip() or HOLD_NEW_REASON)
    elif state == "off":
        conn.execute("DELETE FROM kv WHERE key=?", (db.HOLD_NEW_KEY,))
        conn.commit()
    why = db.kv_get(conn, db.HOLD_NEW_KEY)
    if state != "status":
        log_event(cfg, "loop", "info", "new clips are held" if why else "new clips are not held", reason=why or "")
    return why


def cmd_hold_new(cfg: Config, a: argparse.Namespace) -> int:
    """Hold every new clip until it is released with clip-release (on), or let new clips post as usual (off)."""
    conn = db.connect(cfg)
    try:
        why = set_hold_new(conn, cfg, a.state, getattr(a, "reason", "") or "")
        print(f"new clips are held: {why}" if why else "new clips are not held")
        return 0
    finally:
        conn.close()


def cmd_fix_captions(cfg: Config, a: argparse.Namespace) -> int:
    """Old and new title and caption of every clip held only by hold_new_clips; --apply stores them and lifts that hold."""
    from . import captioncheck

    conn = db.connect(cfg)
    try:
        changes = captioncheck.repair(conn, cfg, apply=a.apply)
        for c in changes:
            print(f"{c['clip_id']}\n  old title:   {c['old_title']}\n  new title:   {c['new_title']}\n"
                  f"  old caption: {c['old_caption']!r}\n  new caption: {c['new_caption']!r}")
        print(f"{len(changes)} held clips " + ("repaired and released" if a.apply else "would be repaired (--apply writes)"))
        return 0
    finally:
        conn.close()


def cmd_clip_release(cfg: Config, a: argparse.Namespace) -> int:
    """Release a clip held by clip-hold back to where it waited (ready, or unpaid) if its file is still on disk."""
    from . import unpaid

    conn = db.connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row, err = _resolve_clip(conn, a.clip_id)
        if err is not None or row is None:
            conn.rollback()
            print(f"not released: {err or 'no such clip'}")
            return 1
        full_id = row["id"]
        campaign_id = row["campaign_id"] or ""
        hold_key = f"{db.CLIP_HOLD_PREFIX}{full_id}"
        if row["status"] != "excluded":
            conn.rollback()
            print(f"not released: clip is {row['status']}")
            return 1
        if db.kv_get(conn, hold_key) is None:
            conn.rollback()
            print("not released: not a held clip")
            return 1
        path = row["path"] or ""
        if not path or not Path(path).is_file():
            conn.rollback()
            print("not released: file gone")
            return 1
        status = unpaid.STATUS if campaign_id == unpaid.CAMPAIGN_ID else "ready"  # "ready" is for paid clips only
        conn.execute("UPDATE clips SET status=? WHERE id=? AND status='excluded'", (status, full_id))
        conn.execute("DELETE FROM kv WHERE key=?", (hold_key,))
        conn.commit()
        log_event(cfg, "loop", "info", "clip released", clip=full_id, campaign_id=campaign_id)
        print(f"released {full_id}")
        return 0
    finally:
        conn.close()


def cmd_digest(cfg: Config, a: argparse.Namespace) -> int:
    from . import digest

    with closing(db.connect(cfg)) as conn:
        text = digest.build(conn, cfg)
        print(text)
        if a.write:
            cfg.logs_dir.mkdir(parents=True, exist_ok=True)
            (cfg.logs_dir / f"digest-{datetime.now():%Y-%m-%d}.txt").write_text(text + "\n", encoding="utf-8")
            digest.notify_owner_items(conn, cfg)
    return 0


def pause_bot(cfg: Config, reason: str = "paused by user") -> str:
    """Write the PAUSE file and return the stored reason."""
    clean = (reason or "").strip() or "paused by user"
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.pause_file.write_text(f"{iso()} {clean}\n", encoding="utf-8")
    return clean


def resume_bot(cfg: Config) -> bool:
    """Remove the PAUSE file if present; returns True if it had been paused."""
    if cfg.pause_file.exists():
        cfg.pause_file.unlink()
        return True
    return False


def resume_account(conn: sqlite3.Connection, cfg: Config, account_id: str, *, full_volume: bool = False) -> dict[str, Any]:
    """Record a manual resume event for an account. Raises KeyError when the account is unknown."""
    known = cfg.account(account_id) is not None or conn.execute(
        "SELECT 1 FROM account_events WHERE account_id=? LIMIT 1", (account_id,)).fetchone()  # also marketplace:<source>
    if not known:
        raise KeyError(account_id)
    if full_volume:
        hard = conn.execute(
            "SELECT kind, ts FROM account_events WHERE account_id=? AND kind IN ('challenge','captcha','action_block') "
            "ORDER BY ts DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        db.record_event(
            conn,
            account_id,
            "resumed",
            f"{db.FULL_VOLUME_RESUME} the stop was a sign-in or wrong-channel problem (autoclip resume-account --full-volume)",
        )
        log_event(cfg, "cli", "info", "account resumed at full volume", account_id=account_id)
        msg = f"resumed {account_id} at full volume" + (
            f"; the limits after {hard['kind']} at {hard['ts']} still apply" if hard else ""
        )
        return {"account_id": account_id, "full_volume": True, "message": msg}
    db.record_event(conn, account_id, "resumed", "owner cleared it by hand (autoclip resume-account)")
    log_event(cfg, "cli", "info", "account resumed by owner", account_id=account_id)
    return {
        "account_id": account_id,
        "full_volume": False,
        "message": f"resumed {account_id}: it may post again, at half volume for a week",
    }


def cmd_pause(cfg: Config, a: argparse.Namespace) -> int:
    pause_bot(cfg, a.reason)
    print(f"paused: posting, submitting, joining, footage re-reads and profile rechecks stop ({cfg.pause_file})")
    return 0


def cmd_resume(cfg: Config, a: argparse.Namespace) -> int:
    print("resumed" if resume_bot(cfg) else "was not paused")
    return 0


def cmd_resume_account(cfg: Config, a: argparse.Namespace) -> int:
    """The owner cleared a challenge, CAPTCHA or login page by hand: end the stop now (half volume follows)."""
    with closing(db.connect(cfg)) as conn:
        try:
            res = resume_account(conn, cfg, a.account_id, full_volume=bool(getattr(a, "full_volume", False)))
        except KeyError:
            print(f"unknown account {a.account_id} (see `autoclip accounts`)", file=sys.stderr)
            return 1
        print(res["message"])
        return 0


def cmd_warmups(cfg: Config, a: argparse.Namespace) -> int:
    """Warm-up stock per scheduled account and skipped list items; --stop and --allow are the owner's copyright switch."""
    with closing(db.connect(cfg)) as conn:  # left open, Windows keeps state.db locked until Python collects it
        return _warmups(conn, cfg, a)


def _warmups(conn: sqlite3.Connection, cfg: Config, a: argparse.Namespace) -> int:
    from . import warmup

    for aid in (a.stop, a.hold, a.allow):
        if aid and cfg.account(aid) is None:
            print(f"unknown account {aid} (see `autoclip accounts`)", file=sys.stderr)
            return 1
    if a.stop:
        warmup.stop(conn, cfg, a.stop, a.reason, strike=a.strike)
    if a.hold:
        warmup.hold(conn, a.hold, a.reason)
    if a.reject:
        if warmup.row_of(conn, a.reject) is None:
            print(f"{a.reject} is not a warm-up clip", file=sys.stderr)
            return 1
        conn.execute("UPDATE clips SET status='excluded' WHERE id=? AND status='ready'", (a.reject,))
        conn.commit()
    if a.allow:
        warmup.allow(conn, a.allow)
    st = warmup.status(conn, cfg)
    if a.json:
        print(json.dumps(st))
        return 0
    for r in st["accounts"]:
        print(f"{r['account']:<14} {r['phase']:<7} next {r['next_kind'] or 'none':<7} warm-ups {r['warmups_ready']} of "
              f"{r['warmups_needed']} ready" + (f", {r['reason']}" if r["reason"] else "")
              + (f", HELD: {r['held']}" if r["held"] else ""))
        for c in r["clips"]:
            print(f"  {c['clip']} {c['title']} {c['path']}")
        for line in r["damaged"]:
            print(f"  skipped {line}")
    print(f"list: {st['items']} usable item(s), {len(st['skipped'])} skipped")
    for line in st["skipped"]:
        print(f"  {line}")
    return 0


def cmd_accounts(cfg: Config, a: argparse.Namespace) -> int:
    """List accounts; --json is read by scripts/windows/login-profiles.ps1."""
    login = {"instagram": "https://www.instagram.com/accounts/login/",
             "youtube": "https://studio.youtube.com/", "tiktok": "https://www.tiktok.com/login"}
    rows: list[dict[str, Any]] = [
        {"id": x.id, "platform": x.platform, "handle": x.handle, "niche": x.niche, "active": x.active,
         "profile_dir": str(x.profile_dir), "login_url": login.get(x.platform, "about:blank")}
        for x in cfg.accounts]
    if a.json:
        print(json.dumps(rows))
    else:
        for r in rows:
            print(f"{r['id']:<14} {r['platform']:<10} {r['profile_dir']}")
        if not rows:
            print(f"no accounts: edit {cfg.accounts_file}")
    return 0


def cmd_research(cfg: Config, a: argparse.Namespace) -> int:
    """research, connections, connect, disconnect: one implementation in autoclip.research.cli (docs/RESEARCH.md 8.3)."""
    try:
        from .research import cli as rcli
    except ImportError as e:
        print(f"error: autoclip.research is not available ({e})", file=sys.stderr)
        log_event(cfg, "cli", "error", "autoclip.research unavailable", error=repr(e))
        return 2
    name = getattr(a, "rname", "")
    a.rfn = rcli.HANDLERS.get(name) or getattr(rcli, f"cmd_{name}", None) if name else rcli.cmd_bare
    return rcli.dispatch(cfg, a)


def cmd_sync_cr(cfg: Config, a: argparse.Namespace) -> int:
    from .submit.sync_cr import sync_contentrewards

    conn = db.connect(cfg)
    try:
        res = sync_contentrewards(conn, cfg, force=True)
    finally:
        conn.close()
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2, default=str))
    else:
        if res.get("ok"):
            print(
                f"ContentRewards sync ok: submissions_updated={res.get('submissions_updated', 0)}, "
                f"missing_on_cr={res.get('missing_on_cr_marked', 0)}, "
                f"followers_synced={res.get('followers_synced', 0)}, "
                f"campaigns_enriched={res.get('campaigns_enriched', 0)}, "
                f"quarantined_ready_clips={res.get('quarantined_ready_clips', 0)}"
            )
        else:
            print(f"ContentRewards sync skipped/failed: {res.get('skipped') or res.get('error')}")
    return 0 if res.get("ok") else 1


def cmd_report_earnings(cfg: Config, a: argparse.Namespace) -> int:
    from . import report_earnings

    print(report_earnings.run(cfg, as_json=bool(getattr(a, "json", False))))
    return 0


def cmd_audit_ready(cfg: Config, a: argparse.Namespace) -> int:
    from . import compliance

    apply = bool(getattr(a, "apply", False))
    conn = db.connect(cfg)
    try:
        res = compliance.quarantine_noncompliant_ready_clips(conn, cfg, apply=apply)
    finally:
        conn.close()
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2, default=str))
        return 0
    mode_label = "quarantined" if apply else "would quarantine (pass --apply to exclude)"
    print(f"Ready clips checked={res['checked']}, kept={res['kept']}, {mode_label}={res['quarantined']}")
    for item in res["items"]:
        print(f"  {item['clip_id']} ({item['campaign_id']}): {item['exclude_reason']}")
    return 0


def cmd_payout(cfg: Config, a: argparse.Namespace) -> int:
    from . import track

    with closing(db.connect(cfg)) as conn:
        ok = track.record_payout(conn, a.submission_id, a.usd, a.status)
    print("recorded" if ok else "unknown submission id")
    return 0 if ok else 1


def cmd_sync_clipster(cfg: Config, args: argparse.Namespace) -> int:
    from .submit import sync_clipster

    conn = db.connect(cfg)
    try:
        res = sync_clipster.sync_clipster(conn, cfg, force=True)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        print(
            f"sync-clipster: ok={res.get('ok')} total={res.get('total')} "
            f"approved={res.get('approved')} pending={res.get('pending')} "
            f"rejected={res.get('rejected')} net=${res.get('accrued_net_usd', 0.0):.2f}"
        )
    return 0


def cmd_sync_vyro(cfg: Config, args: argparse.Namespace) -> int:
    from .submit import sync_vyro

    conn = db.connect(cfg)
    try:
        res = sync_vyro.sync_vyro(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        print(
            f"sync-vyro: ok={res.get('ok')} total={res.get('total')} "
            f"approved={res.get('approved')} pending={res.get('pending')} "
            f"rejected={res.get('rejected')} net=${res.get('accrued_net_usd', 0.0):.2f}"
        )
    return 0


def cmd_sync_all(cfg: Config, args: argparse.Namespace) -> int:
    from . import marketplace_api

    conn = db.connect(cfg)
    try:
        res = marketplace_api.sync_marketplaces(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        earn = res.get("earnings") or {}
        print(
            f"sync-all: total={earn.get('total', 0)} approved={earn.get('approved', 0)} "
            f"net=${earn.get('accrued_net_usd', 0.0):.2f} paid=${earn.get('paid_usd', 0.0):.2f}"
        )
    return 0


def cmd_marketplace(cfg: Config, args: argparse.Namespace) -> int:
    from . import marketplace_api

    mcmd = getattr(args, "mcmd", "")
    as_json = bool(getattr(args, "json", False))
    conn = db.connect(cfg)
    try:
        if mcmd == "campaigns":
            out = marketplace_api.list_campaigns(
                conn, cfg, source=getattr(args, "source", None), search=getattr(args, "search", None)
            )
        elif mcmd == "scout":
            out = marketplace_api.scout_live(conn, cfg, source=getattr(args, "source", None))
        elif mcmd == "clip-source":
            out = marketplace_api.resolve_clip_source(conn, cfg, campaign_id=args.campaign_id)
        elif mcmd == "submit-url":
            out = marketplace_api.submit_campaign_url(
                conn,
                cfg,
                campaign_id=args.campaign_id,
                post_url=args.post_url,
                platform=getattr(args, "platform", None),
            )
        elif mcmd == "sync":
            out = marketplace_api.sync_marketplaces(conn, cfg, source=getattr(args, "source", None))
        elif mcmd == "earnings":
            out = marketplace_api.get_earnings(conn, cfg)
        else:
            out = {"ok": False, "error": "unknown_subcommand", "message": f"Unknown marketplace command: {mcmd}"}
    finally:
        conn.close()

    if as_json:
        print(json.dumps(out))
    else:
        print(json.dumps(out, indent=2))
    return 0 if out.get("ok", True) or mcmd == "submit-url" else 1


def _add_research_parsers(sub: Any) -> None:
    """research (run, list, show, queue, dismiss, restore, mark-used), connections, connect, disconnect (RESEARCH.md 8.3)."""
    def json_flag(sp: argparse.ArgumentParser, nested: bool = False) -> None:
        # nested: the parent `research --json` value survives when the subcommand does not repeat the flag
        sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS if nested else False,
                        help="print exactly one JSON line, last on stdout")

    r = sub.add_parser("research", help="what to clip next and why: velocity of allowed source videos, proof clips",
                       description="Research clips that are gaining views from small accounts, long videos and things about to "
                                   "trend, per active campaign. Public data only, never downloads proof clips.")
    r.set_defaults(fn=cmd_research, rname="")
    json_flag(r)
    rs = r.add_subparsers(dest="rcmd", metavar="research-command")

    def radd(name: str, help_: str) -> argparse.ArgumentParser:
        sp = rs.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=cmd_research, rname=name)
        json_flag(sp, nested=True)
        return sp

    sp = radd("run", "run research now, then print the top 10")
    sp.add_argument("--campaign", action="append", help="only this campaign (repeatable)")
    sp.add_argument("--limit", type=int, help="check at most N campaigns")
    sp.add_argument("--offline", action="store_true", help="no requests, use cached data up to 72 h old")
    sp.add_argument("--refresh", action="store_true", help="ignore fresh cache (budgets and rate limits still apply)")
    sp.add_argument("--scout", action="store_true", help="read the marketplaces first (at most once per source per hour)")
    sp.add_argument("--sources", help="comma separated marketplaces for --scout")
    sp = radd("list", "list saved suggestions")
    sp.add_argument("--campaign")
    sp.add_argument("--kind", default="all", choices=["source", "reference", "all"])
    sp.add_argument("--status", help="comma separated: new,queued,used,dismissed,expired (default new,queued)")
    sp.add_argument("--limit", type=int, default=20)
    sp = radd("show", "show one suggestion")
    sp.add_argument("id")
    sp = radd("queue", "queue a source suggestion (a proof clip queues its related source) and write its hints file")
    sp.add_argument("id")
    sp.add_argument("--mode", default="auto", choices=["auto", "loop", "app"])
    for name, text in (("dismiss", "hide a suggestion"), ("restore", "bring a dismissed or queued suggestion back to new"),
                       ("mark-used", "mark a queued suggestion used")):
        radd(name, text).add_argument("id")

    c = sub.add_parser("connections", help="list marketplace connections (--check re-reads the login state)")
    c.set_defaults(fn=cmd_research, rname="connections")
    c.add_argument("--check", nargs="?", const="all", default=None, metavar="MARKETPLACE")
    c.add_argument("--accounts", action="store_true", help="with --check, also re-read linked posting accounts")
    json_flag(c)
    c = sub.add_parser("connect", help="open the marketplace in a browser window so you can sign in by hand")
    c.set_defaults(fn=cmd_research, rname="connect")
    c.add_argument("marketplace")
    c.add_argument("--timeout-s", dest="timeout_s", type=float, default=600.0)
    c.add_argument("--accounts", action="store_true", help="open the account-linking page and re-read linked accounts on close")
    c.add_argument("--payouts", action="store_true", help="open the payout page in the signed-in profile and re-read amounts on close")
    json_flag(c)
    c = sub.add_parser("disconnect", help="forget a marketplace connection (--purge also deletes its browser profile)")
    c.set_defaults(fn=cmd_research, rname="disconnect")
    c.add_argument("marketplace")
    c.add_argument("--purge", action="store_true")
    json_flag(c)


def cmd_rsi_step(cfg: Config, args: argparse.Namespace) -> int:
    from . import rsi_loop

    conn = db.connect(cfg)
    try:
        res = rsi_loop.run_rsi_step(
            conn,
            cfg,
            niche_filter=getattr(args, "niche", None),
            platform_filter=getattr(args, "platform", None),
        )
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        print(
            f"rsi-step: backend={res.get('backend')} pairs={res.get('pairs_evaluated', 0)} "
            f"kept={res.get('kept', 0)} discarded={res.get('discarded', 0)} "
            f"tickets={res.get('tickets_emitted', 0)}"
        )
    return 0


def cmd_rsi_status(cfg: Config, args: argparse.Namespace) -> int:
    from . import rsi_loop

    conn = db.connect(cfg)
    try:
        st = rsi_loop.rsi_status(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(st, indent=2))
    else:
        print(
            f"rsi-status: last_run={st.get('last_run_at') or 'never'} "
            f"recipes={st.get('recipes_count', 0)} tickets={st.get('tickets_count', 0)}"
        )
        for pair, rec in sorted((st.get("recipes") or {}).items()):
            if isinstance(rec, dict):
                print(
                    f"  - {pair}: preset={rec.get('caption_preset')} "
                    f"crf={rec.get('x264_crf')} fps={rec.get('output_fps_cap')} "
                    f"gen={rec.get('generation')} score={(rec.get('pareto_score') or {}).get('composite')}"
                )
    return 0


def cmd_fleet_status(cfg: Config, args: argparse.Namespace) -> int:
    from . import fleet

    conn = db.connect(cfg)
    try:
        report = fleet.write_fleet_health(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(fleet.format_fleet_status(report))
    return 0


def cmd_fleet_watchdog(cfg: Config, args: argparse.Namespace) -> int:
    from . import fleet

    conn = db.connect(cfg)
    try:
        report = fleet.write_fleet_health(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(fleet.format_fleet_status(report))
    return 0 if report.get("ok") else 1


def cmd_exact_caption(cfg: Config, a: argparse.Namespace) -> int:
    """Store, remove or show the caption and title a paid clip is posted with, character for character."""
    from . import disclosure, exactcaption, loop, unpaid
    from .post import handed_text, paid_text

    if a.file is not None and a.title is None:
        print("error: --file needs --title", file=sys.stderr)
        return 2
    conn = db.connect(cfg)
    try:
        row, err = _resolve_clip(conn, a.clip_id)
        if row is None:
            print(f"error: {err}", file=sys.stderr)
            return 1
        cid = row["id"]
        try:
            if a.file is not None:
                exactcaption.set(conn, cid, Path(a.file).read_bytes().decode("utf-8-sig"), a.title)
                print(f"stored the exact caption of {cid}")
            elif a.clear:
                exactcaption.clear(conn, cid)
                print(f"no exact caption for {cid}")
        except (OSError, ValueError) as e:
            print(f"error: nothing changed: {e}", file=sys.stderr)
            return 1
        if a.show:
            clip, camp = db.get_clip(conn, cid), db.get_campaign(conn, row["campaign_id"] or "")
            if camp is None and clip.campaign_id != unpaid.CAMPAIGN_ID:
                print(f"error: clip {cid} has no campaign", file=sys.stderr)
                return 1
            plat = (clip.best_platform or (camp.platforms if camp else None) or ["instagram"])
            plat = plat if isinstance(plat, str) else plat[0]
            niche = next((x.niche for x in cfg.active_accounts() if x.platform == plat), "")
            camp = loop.with_rules(conn, camp, plat) if camp else unpaid.campaign(plat)
            exact = exactcaption.get(conn, cid)
            caption, tags, _title = loop._post_text(conn, clip, camp, plat, niche, exact)
            if disclosure.paid(camp):
                rules = loop._extra_rules(conn, camp)
                caption, title = paid_text(plat, caption, tags, exact, camp, rules, clip=clip)
                why = exactcaption.pair_problem(camp, exact) or disclosure.posting_problem(caption, camp, plat, rules)
            else:
                caption, title = handed_text(plat, caption, tags, exact, mask=clip.campaign_id != unpaid.CAMPAIGN_ID)
                why = None
            kind = "exact" if exact else "stored unpaid" if clip.campaign_id == unpaid.CAMPAIGN_ID else "written by the bot"
            print(f"caption ({kind}):\n{caption}\n\ntitle: {title}" + (f"\n\nnot posted while: {why}" if why else ""))
        return 0
    finally:
        conn.close()


def cmd_adlabel(cfg: Config, a: argparse.Namespace) -> int:
    from . import adlabel

    conn = db.connect(cfg)
    try:
        if a.adlabel_command == "status":
            for platform, counts in sorted(adlabel.status(conn).items()):
                print(f"{platform}: {counts['labelled']} labelled, {counts['not_labelled']} not labelled")
            return 0
        try:
            rows = adlabel.backfill(conn, cfg, dry_run=a.dry_run, limit=a.limit, account=a.account, post=a.post)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not rows:
            print("No matching published paid posts.")
        for row in rows:
            subject = f"post {row['post']} ({row['platform']}, {row['account']})" if "post" in row else "backfill"
            details = [row[k] for k in ("disclosure", "reason") if k in row]
            print(f"{subject}: {row['action']}" + (f" ({', '.join(details)})" if details else ""))
        return int(any(row["action"] in {"stop", "failed"} for row in rows))
    finally:
        conn.close()


def cmd_hand_campaign(cfg: Config, args: argparse.Namespace) -> int:
    from . import appbridge

    if args.cmd == "campaign-joined":
        result = appbridge.verb_campaign_joined(cfg, campaign_id=args.id)
    else:
        result = appbridge.verb_hand_campaign(cfg, args.cmd, args)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autoclip", description="Autonomous clipping-campaign loop.")
    p.add_argument("--home", help="override AUTOCLIP_HOME")
    p.add_argument("--version", action="version", version=f"autoclip {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def add(name: str, fn, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    add("init", cmd_init, "create AUTOCLIP_HOME, the database and a starter accounts.yaml")
    s = add("scout", cmd_scout, "find and rank campaigns")
    s.add_argument("--report", action="store_true", help="print the top 10 afterwards")
    s.add_argument("--sources", help="comma separated marketplaces to read this time (default: settings.sources)")
    s = add("report", cmd_report, "print the top 10 campaigns in the picker's per-lane work order with each score factor")
    s.add_argument("--all", action="store_true", help="old global view: top 10 by score across every lane and status")
    from . import handcampaign

    handcampaign.add_arguments(add("campaign-add", cmd_hand_campaign, "add or update a pasted campaign"))
    for name, help_text in (
        ("campaign-end", "end a pasted campaign"),
        ("campaign-joined", "record that you joined a campaign by hand"),
        ("campaign-handed-in", "record that you handed in a public post"),
    ):
        add(name, cmd_hand_campaign, help_text).add_argument("--id", required=True)

    s = add("join", cmd_join, "join a picked campaign in the owner's logged-in marketplace profile and read its footage links")
    s.add_argument("campaign_id")
    s.add_argument("--owner-joined", action="store_true", help="Vyro and Clipster: the owner joined by hand, mark it joined")
    s = add("fetch", cmd_fetch, "download source footage for a campaign")
    s.add_argument("campaign_id")
    sp_src = sub.add_parser("source", help="check, add, list, or remove campaign source links (Twitch, Kick, YouTube, Drive, etc.)")
    ssub = sp_src.add_subparsers(dest="scmd", metavar="action")
    ssub.required = True
    ssc = ssub.add_parser("check", help="check at once if a source URL can be used")
    ssc.set_defaults(fn=cmd_source, scmd="check")
    ssc.add_argument("url")
    ssc.add_argument("--json", action="store_true")
    ssa = ssub.add_parser("add", help="check a source URL and add it to a campaign")
    ssa.set_defaults(fn=cmd_source, scmd="add")
    ssa.add_argument("campaign_id")
    ssa.add_argument("url")
    ssa.add_argument("--no-check", action="store_true", help="skip live check before saving")
    ssa.add_argument("--json", action="store_true")
    ssl = ssub.add_parser("list", help="list campaign and user-added source links")
    ssl.set_defaults(fn=cmd_source, scmd="list")
    ssl.add_argument("campaign_id")
    ssl.add_argument("--json", action="store_true")
    ssr = ssub.add_parser("remove", help="remove a user-added source link from a campaign")
    ssr.set_defaults(fn=cmd_source, scmd="remove")
    ssr.add_argument("campaign_id")
    ssr.add_argument("url")
    ssr.add_argument("--json", action="store_true")
    s = add("clip", cmd_clip, "clip every fetched source of a campaign")
    s.add_argument("campaign_id")
    s = add("clean", cmd_clean, "delete footage, clips and work dirs the loop has finished with, and old publikclip jobs")
    s.add_argument("--dry-run", action="store_true", help="list what would be deleted, change nothing")
    s = add("post", cmd_post, "make one post if an account, a clip and the pacing allow it")
    s.add_argument("--account")
    s.add_argument("--clip")
    s.add_argument("--dry-run", action="store_true", help="show what would be posted")
    s = add("submit", cmd_submit, "submit one published, public post to its campaign")
    s.add_argument("--post", type=int, help="post id")
    add("track", cmd_track, "read public view counts, write earnings.csv, re-fit weekly")
    s = add("loop", cmd_loop, "run the autonomous loop (scout, clip, post, submit, track)")
    s.add_argument("--once", action="store_true", help="single pass, then exit")
    s.add_argument("--max-ticks", type=int)
    s.add_argument("--home", default=argparse.SUPPRESS, help="AUTOCLIP_HOME override")
    s = add("loop-worker", cmd_loop_worker, "the loop itself (autoclip loop starts it and restarts it on new code)")
    s.add_argument("--once", action="store_true", help="single pass, then exit")
    s.add_argument("--max-ticks", type=int)
    s.add_argument("--home", default=argparse.SUPPRESS, help="AUTOCLIP_HOME override")
    s = add("reclip", cmd_reclip, "re-render a campaign's not-yet-posted clips (loop must be stopped)")
    s.add_argument("campaign_id")
    s.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
    from .janitor import HOLD_KEEP_H

    s = add("clip-hold", cmd_clip_hold, f"hold a ready clip back from posting (file is kept for {HOLD_KEEP_H} hours, then deleted)")
    s.add_argument("clip_id")
    s.add_argument("--reason", default="", help="why the clip is held")
    s = add("hold-new", cmd_hold_new, "hold every new clip until it is released with clip-release")
    s.add_argument("state", choices=("on", "off", "status"))
    s.add_argument("--reason", default="", help="why new clips are held")
    s = add("fix-captions", cmd_fix_captions, "rewrite the texts of clips held only by hold-new (dry run; --apply writes)")
    s.add_argument("--apply", action="store_true")
    s = add("clip-release", cmd_clip_release, "release a held clip back to ready")
    s.add_argument("clip_id")
    s = add("exact-caption", cmd_exact_caption, "store a caption and title that a paid clip is posted with, character for character")
    s.add_argument("clip_id")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", metavar="PATH", help="text file (UTF-8) with the caption; needs --title")
    g.add_argument("--clear", action="store_true", help="remove it: the bot writes the caption again")
    g.add_argument("--show", action="store_true", help="print what a post would carry")
    s.add_argument("--title", metavar="TEXT", help="YouTube title, at most 69 characters")
    s = add("adlabel", cmd_adlabel, "report and backfill paid post disclosures")
    adlabel_commands = s.add_subparsers(dest="adlabel_command", required=True)
    adlabel_commands.add_parser("status", help="count labelled and unlabelled published paid posts by platform")
    backfill = adlabel_commands.add_parser("backfill", help="check and update published paid YouTube posts")
    backfill.add_argument("--dry-run", action="store_true", help="list planned checks without opening profiles")
    backfill.add_argument("--limit", type=int, default=10, metavar="N", help="maximum YouTube checks, 1 to 10")
    backfill.add_argument("--account", metavar="ID", help="select one posting account")
    backfill.add_argument("--post", metavar="ID", help="select by database post ID or platform video ID")
    s = add("digest", cmd_digest, "print the daily digest")
    s.add_argument("--write", action="store_true", help="also save to logs/digest-DATE.txt")
    s = add("pause", cmd_pause, "create the PAUSE file: stops posting, submitting, joining, footage re-reads and profile rechecks, so no queue builds while paused")
    s.add_argument("reason", nargs="?", default="manual")
    add("resume", cmd_resume, "remove the PAUSE file")
    s = add("resume-account", cmd_resume_account, "owner cleared a challenge by hand: let this account post again")
    s.add_argument("account_id")
    s.add_argument("--full-volume", action="store_true",
                   help="the stop was only a sign-in or wrong-channel problem: skip the half volume week (a challenge, "
                        "captcha or action block keeps its own)")
    s = add("warmups", cmd_warmups, "warm-up stock of new accounts and why list items are skipped")
    s.add_argument("--stop", metavar="ACCOUNT", help="stop warm-ups on an account (copyright claim, block or strike)")
    s.add_argument("--reason", default="stopped by the owner", help="with --stop or --hold")
    s.add_argument("--hold", metavar="ACCOUNT", help="keep rendering, post no warm-up on this account")
    s.add_argument("--reject", metavar="CLIP", help="never post this warm-up clip")
    s.add_argument("--strike", action="store_true", help="with --stop: it was a strike, so also stop the whole account")
    s.add_argument("--allow", metavar="ACCOUNT", help="lift a stop or a hold")
    s.add_argument("--json", action="store_true")
    s = add("accounts", cmd_accounts, "list configured accounts")
    s.add_argument("--json", action="store_true")
    _add_research_parsers(sub)
    s = add("payout", cmd_payout, "record a payout seen in the marketplace (manual entry)")
    s.add_argument("submission_id")
    s.add_argument("usd", type=float)
    s.add_argument("--status", default=None, help="e.g. approved, paid")
    s = add("sync-cr", cmd_sync_cr, "sync live ContentRewards approvals, payouts, followers, and campaign rules")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("sync-clipster", cmd_sync_clipster, "sync live Clipster submission approvals, views, and net earnings")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("sync-vyro", cmd_sync_vyro, "sync live Vyro clip approvals, views, and payouts")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("sync-all", cmd_sync_all, "sync ContentRewards, Clipster, and Vyro and update earnings.csv")
    s.add_argument("--json", action="store_true", help="output JSON")

    mp = sub.add_parser("marketplace", help="JSON bridge for campaigns, live scout, clip-source, submit-url, sync, and earnings")
    msub = mp.add_subparsers(dest="mcmd", metavar="action")
    mc = msub.add_parser("campaigns", help="list active marketplace campaigns")
    mc.set_defaults(fn=cmd_marketplace, mcmd="campaigns")
    mc.add_argument("--source", default=None)
    mc.add_argument("--search", default=None)
    mc.add_argument("--json", action="store_true")

    ms = msub.add_parser("scout", help="run live scout and return updated campaigns")
    ms.set_defaults(fn=cmd_marketplace, mcmd="scout")
    ms.add_argument("--source", default=None)
    ms.add_argument("--json", action="store_true")

    mcs = msub.add_parser("clip-source", help="resolve clippable footage source and preset for a campaign")
    mcs.set_defaults(fn=cmd_marketplace, mcmd="clip-source")
    mcs.add_argument("campaign_id")
    mcs.add_argument("--json", action="store_true")

    msu = msub.add_parser("submit-url", help="submit a published https:// post URL to a campaign")
    msu.set_defaults(fn=cmd_marketplace, mcmd="submit-url")
    msu.add_argument("campaign_id")
    msu.add_argument("post_url")
    msu.add_argument("--platform", default=None, help="youtube, instagram or tiktok")
    msu.add_argument("--json", action="store_true")

    msy = msub.add_parser("sync", help="sync approvals and earnings across marketplaces")
    msy.set_defaults(fn=cmd_marketplace, mcmd="sync")
    msy.add_argument("--source", default=None)
    msy.add_argument("--json", action="store_true")

    me = msub.add_parser("earnings", help="return unified marketplace earnings and submission rows")
    me.set_defaults(fn=cmd_marketplace, mcmd="earnings")
    me.add_argument("--json", action="store_true")
    s = add("report-earnings", cmd_report_earnings, "print separate ContentRewards approved/paid/pending/rejected vs estimated earnings")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("audit-ready", cmd_audit_ready, "audit ready clips against campaign compliance rules (--apply excludes defective clips)")
    s.add_argument("--apply", action="store_true", help="mark non-compliant ready clips as status='excluded'")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("rsi-step", cmd_rsi_step, "run one MAP-Elites + reflective RSI evolution cycle across active (niche, platform) pairs")
    s.add_argument("--niche", default=None, help="restrict to a single niche lane")
    s.add_argument("--platform", default=None, help="restrict to a single platform (youtube, instagram or tiktok)")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("rsi-status", cmd_rsi_status, "show evolved RSI winning recipes and recurring defect tickets")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("fleet-status", cmd_fleet_status, "audit every active account (posts, ready clips, next slot, deadlocks) and write fleet_health.json")
    s.add_argument("--json", action="store_true", help="output JSON")
    s = add("fleet-watchdog", cmd_fleet_watchdog, "exit non-zero with crisp alerts if any non-warmup active account is stalled, blocked, or starved")
    s.add_argument("--json", action="store_true", help="output JSON")
    from . import cli_fixes

    cli_fixes.register(sub)
    from . import appbridge, remote

    remote.register(sub)
    app_p = sub.add_parser("app", add_help=False, help="JSON bridge for the publikclip desktop app")
    app_p.set_defaults(fn=appbridge.cmd_app)
    app_p.add_argument("app_args", nargs=argparse.REMAINDER)
    from . import appeal

    appeal.register(sub)
    return p


_RESEARCH_CMDS = ("research", "connections", "connect", "disconnect", "marketplace")


def _split_app_argv(args: list[str]) -> tuple[str | None, list[str]] | None:
    """If `args` invokes `autoclip [--home <dir>] app ...`, return (home, app_args), else None.

    Intercepts before argparse so `autoclip app --help`, `-h`, and unknown flags always emit one
    JSON line and exit 0 (AB1) instead of argparse exiting with code 2.
    """
    home_val: str | None = None
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--home" and i + 1 < n:
            home_val = args[i + 1]
            i += 2
            continue
        if tok.startswith("--home="):
            home_val = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "app":
            return home_val, list(args[i + 1:])
        return None
    return None


def _utf8_output() -> None:
    """Windows gives a pipe the old code page: "José" arrives broken and an emoji stops the command."""
    for stream in (sys.stdout, sys.stderr):
        if (getattr(stream, "encoding", None) or "utf-8").lower().replace("-", "") != "utf8" \
                and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    args = list(sys.argv[1:] if argv is None else argv)
    app_split = _split_app_argv(args)
    if app_split is not None:
        from . import appbridge

        home_val, app_args = app_split
        try:
            cfg = load(home_val)
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"ok": False, "code": "config_error", "error": f"Could not load bot config: {e}"}))
            return 0
        ns = argparse.Namespace(home=home_val, cmd="app", app_args=app_args, fn=appbridge.cmd_app)
        try:
            return int(appbridge.cmd_app(cfg, ns) or 0)
        except KeyboardInterrupt:
            return 130
    p = build_parser()
    first = next((x for x in args if not x.startswith("-")), "")
    try:
        a = p.parse_args(args)
    except SystemExit as e:
        if first in _RESEARCH_CMDS and e.code == 2:
            if "--json" in args:
                print(json.dumps({"ok": False, "error": "bad_args", "message": "bad arguments"}))
            return 1
        raise
    if not getattr(a, "fn", None):
        p.print_help()
        return 0
    if a.cmd == "app":
        try:
            cfg = load(a.home)
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"ok": False, "code": "config_error", "error": f"Could not load bot config: {e}"}))
            return 0
    else:
        cfg = load(a.home)
        cfg.ensure_dirs()
    try:
        return int(a.fn(cfg, a) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
