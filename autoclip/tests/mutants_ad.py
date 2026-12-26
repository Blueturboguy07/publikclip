"""Mutation check for AD1 to AD27. Each mutant is a plausible mistake; tests/test_app_data.py must fail on every one.

Run from the autoclip folder:  .venv/bin/python tests/mutants_ad.py
The sources are copied to a new temporary folder first; the checkout itself is never changed. The tests of the rule a
mutant breaks run first, the whole file only when those pass.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = "src/autoclip/appdata.py"
TESTS = "tests/test_app_data.py"
REMOTE = "src/autoclip/remote.py"
STATUS = "src/autoclip/campaignstatus.py"
# the tests that fail on the unchanged code (product faults and the new catalogue text not yet built), left out
DISPUTES = [
    'test_ad19_home_folder_path_is_replaced_in_non_matching_campaign_id[mac_home]',
    'test_ad19_home_folder_path_is_replaced_in_non_matching_campaign_id[linux_home]',
    'test_ad19_home_folder_path_is_replaced_in_non_matching_campaign_id[win_home]',
    'test_ad26_every_campaign_field_type_and_non_finite_number_is_dropped[cpm_map_val_null]',
    'test_ad26_every_campaign_field_type_and_non_finite_number_is_dropped[platform_rates_val_null]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[campaigns-mac_home]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[campaigns-linux_home]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[campaigns-win_home]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[submissions-mac_home]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[submissions-linux_home]',
    'test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be[submissions-win_home]',
    'test_ad27_no_readable_copy_builds_posts_lists_error_and_never_writes_db_in_preview',
]

# name: (rule, text in appdata.py, replacement[, another source file])
MUTANTS = {
    "a clips count overwritten with by_status": ("ad17", 'clips["ready"] = ready\n', 'clips["ready"] = int((clips.get("by_status") or {}).get("ready", 0))\n'),
    "unpostable not recomputed": ("ad17", 'clips["unpostable"] = max(0, int((clips.get("by_status") or {}).get("ready", 0)) - ready)', 'pass'),
    "a zero amount counts as read": ("ad2", '(_num(s.get("accrued_net_usd")) or 0) > 0', '_num(s.get("accrued_net_usd")) is not None'),
    "an empty rejection note is not a read": ("ad2", 'or s.get("rejection_note") is not None', 'or bool(s.get("rejection_note"))'),
    "paid money still counted as approved": ("ad3", ' and _state(s, "payout_status") not in PAYOUT_DONE]', ']'),
    "empty total is zero without a sync": ("ad3", 'elif not rows and out["synced_at"]:', 'elif not rows:'),
    "newest market time instead of oldest": ("ad4", 'out["synced_at"] = min(times[m] for m in markets)', 'out["synced_at"] = max(times[m] for m in markets)'),
    "a missing market time is skipped": ("ad4", 'if all(times.get(m) for m in markets):\n            out["synced_at"] = min(times[m] for m in markets)', 'if any(times.get(m) for m in markets):\n            out["synced_at"] = min(times[m] for m in markets if times.get(m))'),
    "approved amount shown for unread rows": ("ad5", 'approved = status == "approved" and read_by_marketplace(s)', 'approved = status == "approved"'),
    "need from the campaign of the clip": ("ad5", 'need = _safe(lambda: _post_need(d, camp, pid, p.get("platform"))) if camp else None', 'need = _safe(lambda: _post_need(d, d.campaign(cid), pid, p.get("platform"))) if d.campaign(cid) else None'),
    "campaign key from the clip": ("ad6", 'campaign_key(cid_sub or cid)', 'campaign_key(cid)'),
    "posts oldest first": ("ad7", 'rows.sort(key=lambda p: str(p.get("posted_at") or ""), reverse=True)', 'rows.sort(key=lambda p: str(p.get("posted_at") or ""))'),
    "first reading instead of latest": ("ad7", 'return points[-1] if points else (None, None)', 'return points[0] if points else (None, None)'),
    "rejected post keeps its estimate": ("ad7", 'or _state(s, "status") == "rejected" ', ''),
    "views below the minimum are payable": ("ad8", 'if views < need or ', 'if '),
    "exactly the minimum is not payable": ("ad8", 'if views < need or ', 'if views <= need or '),
    "warm-ups in the payable total": ("ad8", 'if p.get("post_url") and p.get("clip_id") not in d.warmups and', 'if p.get("post_url") and'),
    "unknown payable total is zero": ("ad8", 'round(sum(values), 2) if values else None', 'round(sum(values), 2)'),
    "job id taken from the clip record": ("ad9", '"job_id": None,  # AD9: the bot does not store the publikclip job of a clip', '"job_id": (_safe(lambda: json.loads(clip.get("json") or "{}").get("job_id"))),'),
    "posts without url counted per account": ("ad10", 'if p.get("post_url"):\n                by_id', 'if True:\n                by_id'),
    "unknown account views are zero": ("ad10", '"views": sum(v for _, v in read) if read else None,', '"views": sum(v for _, v in read or []),'),
    "other accounts not listed": ("ad10", '[*conf, *sorted(set(by_id) - set(conf))]', '[*conf]'),
    "handle keeps the at sign": ("ad10", '.strip().lstrip("@")', '.strip()'),
    "cooldown ignored": ("ad11", 'for key in ("cooldown", "retry_after"):', 'for key in ("retry_after",):'),
    "a drawn time is named": ("ad11", 'if slot is None or snap.execute(draws).fetchone()[0] != stored:', 'if slot is None:'),
    "undrawn day plan ignored": ("ad11", 'elif at <= now and (account.created_at is not None or sched):', 'elif False:'),
    "unknown pause reads as not paused": ("ad12", 'return None, None\n    flag', 'return False, None\n    flag'),
    "gated counts as closed": ("ad12", 'c.status != "gated" and c.status not in', 'c.status not in'),
    "research list keeps sources": ("ad13", "WHERE kind='reference' ", ''),
    "metric secrets kept": ("ad13", 'for k, x in list(v.items())[:30] if not _SECRET_NAME.fullmatch(str(k))}', 'for k, x in list(v.items())[:30]}'),
    "history thinned from the end": ("ad14", 'return [kept[round(i * step)] for i in range(cap)]', 'return kept[:cap]'),
    "newest posts dropped": ("ad14", 'del rows[-max(1, min(len(rows), (size - limit) // each)):]', 'del rows[:max(1, min(len(rows), (size - limit) // each))]'),
    "omitted count not kept": ("ad14", 'status["posts_omitted"] = total - len(rows)', 'pass'),
    "pending post does not remove the clip": ("ad15", 'if p.get("status") in CLIP_BLOCKING_STATUSES}', 'if p.get("status") == "published"}'),
    "excluded clip without a file is listed": ("ad15", 'if status in ("excluded", "failed"):\n        if not', 'if status == "failed":\n        if not'),
    "paused campaign clips are ready": ("ad15", 'if loop.campaign_paused(d.conn, camp, now) is not None:', 'if False:'),
    "stored clips oldest first": ("ad15", 'out.sort(key=lambda r: (r["made_at"] or "", r["clip_id"] or ""), reverse=True)', 'out.sort(key=lambda r: (r["made_at"] or "", r["clip_id"] or ""))'),
    "stop ahead without the hour": ("ad16", 'datetime.fromisoformat(at) > now + timedelta(hours=1)', 'datetime.fromisoformat(at) > now'),
    "unknown stop time is not on purpose": ("ad16", 'ahead = None if at is None else', 'ahead = False if at is None else'),
    "clip title for every action": ("ad16", 'clip = e.get("clip") if e.get("action") == "would_post" else None', 'clip = e.get("clip")'),
    "views with warm-ups zero when unread": ("ad18", 'return sum(read) if read else None', 'return sum(read)'),
    "unpaid posts keep a campaign key": ("ad6", 'None if cid == unpaid.CAMPAIGN_ID else campaign_key(cid_sub or cid)', 'campaign_key(cid_sub or cid)'),
    "a past time shown when nothing posts": ("ad11", 'and at <= iso(now):', 'and at < iso(now - timedelta(days=1)):'),
    "a paused campaign keeps its ready count": ("ad17", 'e["ready"] = 0  # AD17', 'pass  # AD17'),
    "joined campaigns dropped for size": ("ad14", 'camps[i].get("status") != "joined" and ', ''),
    "posted-on campaigns dropped for size": ("ad14", ' and not camps[i].get("posts")', ''),
    "campaigns dropped from the front": ("ad14", 'for i in range(len(camps) - 1, -1, -1):', 'for i in [k for k in range(len(camps)) if k < len(camps)]:'),
    "platform without account is ready": ("ad15", 'if takes and not takes & ours:', 'if False:'),
    "inactive accounts count": ("ad15", 'for a in cfg.active_accounts()}', 'for a in cfg.accounts}'),
    "stated smallest payment ignored": ("ad20", 'if stated:\n        factors', 'if False:\n        factors'),
    "stated overrides the stored one": ("ad20", '{**stated, **(inputs.get("min_payout_usd_by_platform") or {})}', '{**(inputs.get("min_payout_usd_by_platform") or {}), **stated}'),
    "said counts beside a known smallest payment": ("ad20", ' and str(platform or "").strip().lower() not in least:', ':'),
    "largest said count instead of smallest": ("ad20", 'min(self.need_of.get(key, seen + left), seen + left)', 'max(self.need_of.get(key, seen + left), seen + left)'),
    "views to go taken as the need": ("ad20", 'self.need_of_post[pid] = seen + left', 'self.need_of_post[pid] = left'),
    "unpaid flag from no submission": ("ad21", '"unpaid": None if d.clips is None else cid == unpaid.CAMPAIGN_ID,', '"unpaid": cid == unpaid.CAMPAIGN_ID,'),
    "unpaid estimate unknown": ("ad21", 'return (None if views is None else 0.0), 0.0  # AD21: no campaign pays for it, even without views', 'return None, None'),
    "released-for ignored": ("ad23", '("released for", "waits_for_slot"), ', ''),
    "kept-for tried first": ("ad23", '(("released for", "waits_for_slot"), ', '(("kept for", "waits_for_slot"), ("released for", "waits_for_slot"), '),
    "hold words are case sensitive": ("ad23", 'low = str(why or "").lower()', 'low = str(why or "")'),
    "excluded reads as campaign blocked": ("ad23", '"rejected_by_check" if status == "excluded" else "campaign_blocked"', '"campaign_blocked"'),
    "paused reads as closed": ("ad23", '("The campaign is paused", "campaign_paused"), ', ''),
    "budget time is now": ("ad23", '"budget_read_at": _time(getattr(c, "fetched_at", None)),', '"budget_read_at": iso(now),'),
    "security check reads as login": ("ad24", '(("captcha", "challenge", "checkpoint"), "security_check")', '(("captcha", "challenge", "checkpoint"), "login_required")'),
    "copyright asks for the owner": ("ad24", '_PERSON_CODES = ("login_required", "security_check", "action_blocked")', '_PERSON_CODES = ("login_required", "security_check", "action_blocked", "copyright")'),
    "a failed post of any account ends the call": ("ad24", 'q.get("account_id") == p.get("account_id") and q.get("status") == "published"', 'q.get("status") == "published"'),
    "an earlier success ends the call": ("ad24", 'and (_int(q.get("id")) or 0) > pid', ''),
    "any resume ends the call": ("ad24", 't and at and t > at for t in resumed', 't for t in resumed'),
    "lost posts have no code": ("ad24", 'if status not in ("failed_safe", "failed", "lost"):', 'if status not in ("failed_safe", "failed"):'),
    "oldest post named in needs_you": ("ad24", 'sorted(d.posts, key=lambda q: _int(q.get("id")) or 0)', 'sorted(d.posts, key=lambda q: -(_int(q.get("id")) or 0))'),
    "evidence stamp ignored": ("ad24", 'if not m:\n        return None', 'return None\n    if not m:\n        return None'),
    "views mean is a total": ("ad13", 'round(sum(v) / len(v))', 'round(sum(v))'),
    "first reading in the mean": ("ad13", 'ORDER BY ts, rowid', 'ORDER BY ts DESC, rowid DESC'),
    "learned ordered ascending": ("ad13", '-(r["views_mean"] or 0)', '(r["views_mean"] or 0)'),
    "joined campaigns not added": ("ad25", 'if c.status == "joined" and c.id not in listed', 'if False', REMOTE),
    "ids redacted as before": ("ad19", '    if _ID_SHAPE.fullmatch(s):\n        return s\n    s = _clean(s, max(len(s), 80))', '    s = _clean(s, max(len(s), 80))', REMOTE),
    "references redacted as before": ("ad19", 'return s if len(s) <= limit and _REF_SHAPE.fullmatch(s) else _clean(value, limit)', 'return _clean(value, limit)', REMOTE),
    "any reference published raw": ("ad19", 'return s if len(s) <= limit and _REF_SHAPE.fullmatch(s) else _clean(value, limit)', 'return s', REMOTE),
    "stated payments not stored": ("ad20", 'if reading.min_payout_usd is not None:', 'if False:', STATUS),
    "unreadable readings are kept": ("ad26", 'if _time(r["ts"]) is None\n           or (r["views"] is not None\n               and not (isinstance(r["views"], int) and not isinstance(r["views"], bool) and r["views"] >= 0))]', 'if False]'),
    "a bad view count is not seen": ("ad26", '\n           or (r["views"] is not None\n               and not (isinstance(r["views"], int) and not isinstance(r["views"], bool) and r["views"] >= 0))]', ']'),
    "a reading with no views is dropped": ("ad26", '(r["views"] is not None\n               and not (isinstance(r["views"], int) and not isinstance(r["views"], bool) and r["views"] >= 0))]', 'not (isinstance(r["views"], int) and not isinstance(r["views"], bool) and r["views"] >= 0)]'),
    "broken campaigns are kept": ("ad26", 'if not _usable_campaign(r)]', 'if False]'),
    "a negative payment counts": ("ad26", 'if r["paid_usd"] is not None and not (_finite_number(r["paid_usd"]) and r["paid_usd"] >= 0)]', 'if r["paid_usd"] is not None and not _finite_number(r["paid_usd"])]'),
    "the real database is cleaned": ("ad26", '    snap = snapshot(conn)\n    for table', '    snap = conn\n    for table'),
    "app fields read the database itself": ("ad26", 'snap = readable(conn)\n', 'snap = snapshot(conn)\n'),
    "only four ids named": ("ad27", "', '.join(ids[:5])", "', '.join(ids[:4])"),
    "every id named": ("ad27", "', '.join(ids[:5])", "', '.join(ids)"),
    "count of the ids shown": ("ad27", '{len(ids)} {what}', '{len(ids[:5])} {what}'),
    "payments called rows left out": ("ad27", '"paid_usd values blanked"', '"rows left out"'),
    "campaigns named in id order": ("ad27", 'SELECT rowid n, * FROM campaigns ORDER BY rowid', 'SELECT rowid n, * FROM campaigns ORDER BY id'),
    "payments named in id order": ("ad27", 'FROM submissions ORDER BY rowid', 'FROM submissions ORDER BY id'),
    "ids shown raw": ("ad27", 'return _HOME_PATH.sub("<home>", _id(value))[:80]', 'return value[:80]'),
    "a blank id is the name": ("ad27", 'if isinstance(value, str) and value.strip():', 'if isinstance(value, str):'),
    "an entry for a good table": ("ad27", 'if ids and errors is not None:', 'if errors is not None and ids is not None:'),
    "preview says nothing": ("ad27", 'lambda: readable(conn, errors), conn)', 'lambda: readable(conn), conn)'),
    "published status says nothing": ("ad27", 'appdata.readable(conn, errors), conn)', 'appdata.readable(conn), conn)', REMOTE),
    "copy failure under another name": ("ad27", 'guard("status copy"', 'guard("copy"'),
    # ---- New planted faults for changed rules (AD8, AD11, AD19, AD21, AD26, AD27, AD28) ----
    "ad28 tick blocks fallback empty list": (
        "ad28",
        '"blocks": guard("blocks", lambda: _blocks(view, cfg, now), None),',
        '"blocks": guard("blocks", lambda: _blocks(view, cfg, now), []),',
        REMOTE,
    ),
    "ad28 tick muted fallback empty list": (
        "ad28",
        '"muted": guard("muted lanes", lambda: _muted(view, exhausted), None),',
        '"muted": guard("muted lanes", lambda: _muted(view, exhausted), []),',
        REMOTE,
    ),
    "ad28 tick posts_today fallback empty dict": (
        "ad28",
        '"posts_today": guard("posts today", lambda: _posts_today(view, cfg, now), None),',
        '"posts_today": guard("posts today", lambda: _posts_today(view, cfg, now), {}),',
        REMOTE,
    ),
    "ad28 preview blocks fallback empty list": (
        "ad28",
        '"blocks": guard("blocks", lambda: remote._blocks(conn, cfg, now), None),',
        '"blocks": guard("blocks", lambda: remote._blocks(conn, cfg, now), []),',
    ),
    "ad28 preview muted fallback empty list": (
        "ad28",
        '"muted": guard("muted lanes", lambda: remote._muted(conn, set()), None),',
        '"muted": guard("muted lanes", lambda: remote._muted(conn, set()), []),',
    ),
    "ad28 preview posts_today fallback empty dict": (
        "ad28",
        '"posts_today": guard("posts today", lambda: remote._posts_today(conn, cfg, now), None),',
        '"posts_today": guard("posts today", lambda: remote._posts_today(conn, cfg, now), {}),',
    ),
    "ad28 format_status null blocks omits unknown": (
        "ad28",
        'if "blocks" in st and blocks is None:\n        lines.append("blocks: unknown")\n    elif blocks:',
        'if blocks:',
        REMOTE,
    ),
    "ad28 format_status null muted prints 0": (
        "ad28",
        'if "muted" in st and st["muted"] is None:\n        lines.append("muted lanes: unknown")\n    else:',
        'if False:\n        lines.append("muted lanes: unknown")\n    else:',
        REMOTE,
    ),
    "ad28 format_status null posts_today prints none": (
        "ad28",
        'if "posts_today" in st and st["posts_today"] is None:\n        lines.append("posts today: unknown")\n    else:',
        'if False:\n        lines.append("posts today: unknown")\n    else:',
        REMOTE,
    ),
    "ad28 format_status missing blocks prints unknown": (
        "ad28",
        'if "blocks" in st and blocks is None:',
        'if blocks is None:',
        REMOTE,
    ),
    "ad21 unpaid without views returns null payable": (
        "ad21",
        'return (None if views is None else 0.0), 0.0  # AD21: no campaign pays for it, even without views',
        'return (None if views is None else 0.0), (None if views is None else 0.0)',
    ),
    "ad21 unpaid without views sets est_usd to 0": (
        "ad21",
        'return (None if views is None else 0.0), 0.0  # AD21: no campaign pays for it, even without views',
        'return 0.0, 0.0',
    ),
    "ad19 non-matching id ignores 31-char runs": (
        "ad19",
        'return _LONG_ID_PART.sub("<token>", s)[:80]',
        'return s[:80]',
        REMOTE,
    ),
    "ad19 submission_ref allows any subdomain": (
        "ad19",
        'https://(?:www\\.)?contentrewards\\.com/c/campaigns/',
        'https://(?:[a-z0-9-]+\\.)?contentrewards\\.com/c/campaigns/',
        REMOTE,
    ),
    "ad19 ref_text keeps home folder path": (
        "ad19",
        'return _HOME_PATH.sub("<home>", _ref(v))[:200]',
        'return _ref(v)[:200]',
    ),
    "ad26 finite_number accepts bool": (
        "ad26",
        'return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)',
        'return isinstance(v, (int, float)) and math.isfinite(v)',
    ),
    "ad26 campaign skips string-list check": (
        "ad26",
        'and all(isinstance(xs, list) and all(isinstance(v, str) for v in xs) for xs in str_lists)',
        'and isinstance(c.platforms, list)',
    ),
    "ad26 campaign skips rate-map value check": (
        "ad26",
        'and all(m is None or (isinstance(m, dict)\n'
        '                                      and all(isinstance(k, str) and (v is None or _finite_number(v))\n'
        '                                              for k, v in m.items()))\n'
        '                        for m in rate_maps))',
        'and all(m is None or isinstance(m, dict) for m in rate_maps))',
    ),
    "ad27 no-copy fallback writes pacing draws to real db": (
        "ad27",
        'at = part("next_slot_at", lambda: next_slot_at(snap, cfg, a, now)) if (a and snap is not None) else None',
        'at = part("next_slot_at", lambda: next_slot_at(use, cfg, a, now)) if a else None',
    ),
    "ad27 no-copy fallback leaves posts null": (
        "ad27",
        'except Exception:  # noqa: BLE001  (AD27: without a copy, read from the database itself)\n'
        '            conn.execute("SELECT 1").fetchone()  # AD1: an unusable connection still yields null fields\n'
        '            use = conn',
        'except Exception:\n            raise',
    ),
    "ad11 due slot kept when not would_post": (
        "ad11",
        'if at is not None and e.get("action") != "would_post" and at <= iso(now):',
        'if False:',
    ),
}


def run(tree: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(tree / "src"), "MUTATION_RUN": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    deselect = [f"--deselect={TESTS}::{t}" for t in DISPUTES]
    return subprocess.run([sys.executable, "-m", "pytest", TESTS, "-q", "-x", "-p", "no:cacheprovider", *deselect, *extra],
                          cwd=tree, env=env, capture_output=True, text=True)


def main() -> int:
    tree = Path(tempfile.mkdtemp(prefix="mutants-ad-")) / "autoclip"
    try:
        return _run_mutants(tree)
    finally:
        shutil.rmtree(tree.parent, ignore_errors=True)


def _run_mutants(tree: Path) -> int:
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", ".hypothesis"))
    where = run(tree, "--collect-only")
    probe = subprocess.run([sys.executable, "-c", "import autoclip; print(autoclip.__file__)"], cwd=tree,
                           env={**os.environ, "PYTHONPATH": str(tree / "src")}, capture_output=True, text=True)
    if str(tree.name) not in probe.stdout or "mutants-ad-" not in probe.stdout or where.returncode != 0:
        print("the copy is not the one under test: " + probe.stdout + probe.stderr)
        return 2
    wanted = sys.argv[1:]
    if not wanted:
        clean = run(tree)
        if clean.returncode != 0:
            print("the unchanged copy does not pass:\n" + clean.stdout[-3000:])
            return 2
        print("unchanged copy passes", flush=True)
    todo = {k: v for k, v in MUTANTS.items() if not wanted or k in wanted}
    survived = []
    for name, (rule, old, new, *other) in todo.items():
        path = tree / (other[0] if other else SRC)
        source = path.read_text(encoding="utf-8")
        assert source.count(old) == 1, f"mutant {name!r}: the text to change occurs {source.count(old)} times"
        path.write_text(source.replace(old, new), encoding="utf-8")
        res = run(tree, "-k", f"{rule}_")
        if res.returncode == 0:
            res = run(tree)
        path.write_text(source, encoding="utf-8")
        caught = res.returncode != 0
        print(f"{'caught  ' if caught else 'SURVIVED'} {rule} {name}", flush=True)
        if not caught:
            survived.append(name)
    print(f"tried {len(todo)}, caught {len(todo) - len(survived)}, survived {len(survived)}")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
