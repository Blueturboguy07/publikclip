#!/usr/bin/env python3
"""Stands where the app looks for `uv`, and behaves like the pipeline it would start: it prints
the pipeline's JSON lines, writes the session's folder, and starts a tree of processes that work
in that folder (yt-dlp, ffmpeg, Python workers).

What it does comes from <world>/scenario.json, keyed by the kind of work (run, resume,
render-clip, bootstrap). Every process it makes writes one line in <world>/pids.jsonl, keeps the
world's folder in its command line, and is therefore found again by `ps`.

Three watchmen are built in. A process of a tree writes to <world>/log.jsonl
  - "signal"  when it gets a signal it can see,
  - "homeless" when the session's folder is gone while the process still works,
  - "ended"   when it ended by itself.
"""
import json
import os
import random
import signal
import sys
import time

WORLD = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
HOME = os.environ["PUBLIKCLIP_HOME"]


def log(name, **row):
    fd = os.open(os.path.join(WORLD, name), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (json.dumps(row) + "\n").encode())
    os.close(fd)


def say(**event):
    try:
        os.write(1, (json.dumps(event) + "\n").encode())
    except OSError:
        pass


args = sys.argv[1:]
args = args[args.index("publikclip") + 1:] if "publikclip" in args else args
args = [a for a in args if a != "--jsonl"]
kind = args[0]
if kind == "edit" and args[1] == "render-clip":
    kind = "render-clip"
elif kind == "audio" and args[1] == "bootstrap":
    kind = "bootstrap"
elif kind not in ("run", "resume"):
    print(json.dumps({"ok": True, "items": [], "connected": False, "audio": []}))
    sys.exit(0)

plan = json.load(open(os.path.join(WORLD, "scenario.json"))).get(kind, {})
tag = "%s-%d" % (kind, os.getpid())
job = None
if kind == "resume":
    job = args[1]
elif kind == "render-clip":
    job = args[2]
log("starts.jsonl", tag=tag, kind=kind, args=args, pid=os.getpid(), t=time.time())


def watch_signals(ignore_term):
    def seen(num, _frame):
        log("log.jsonl", what="signal", tag=tag, pid=os.getpid(), signal=num)
        if not (ignore_term and num in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)):
            os._exit(128 + num)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1, signal.SIGUSR2, signal.SIGQUIT):
        signal.signal(s, seen)


def work(node, folder, until):
    """One process: its children first, then work in the session's folder until it is stopped."""
    log("pids.jsonl", tag=tag, kind=kind, job=job, pid=os.getpid())
    watch_signals(node.get("ignore_term"))
    for child in node.get("children", []):
        if os.fork() == 0:
            if child.get("orphan"):
                # its starter goes away, as with a yt-dlp that dies and leaves its ffmpeg
                if os.fork():
                    os._exit(0)
            work(child, folder, until)
            os._exit(0)
    n = 0
    while time.time() < until:
        n += 1
        if folder:
            if not os.path.isdir(folder):
                log("log.jsonl", what="homeless", tag=tag, pid=os.getpid())
                # a real tool writes its next file all the same
                os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "part-%d.tmp" % os.getpid()), "ab") as f:
                f.write(b"x" * 256)
        if node.get("breeds"):
            # always a new short-lived process, so a stop meets one that was just born
            if os.fork() == 0:
                log("pids.jsonl", tag=tag, kind=kind, job=job, pid=os.getpid())
                end = time.time() + 20
                while time.time() < end:
                    time.sleep(0.05)
                os._exit(0)
            if n > 40:
                node["breeds"] = False
        time.sleep(0.02)


time.sleep(plan.get("before_job", 0))
if kind == "run":
    source = args[1]
    job = time.strftime("%Y%m%d-%H%M%S-") + "%06x" % random.randrange(1 << 24)
    os.makedirs(os.path.join(HOME, "jobs", job))
folder = os.path.join(HOME, "jobs", job) if job else None
if kind in ("run", "resume"):
    meta_path = os.path.join(folder, "job.json")
    try:
        meta = json.load(open(meta_path))
    except OSError:
        meta = {"source": args[1]}
    meta.update(status="running", error=None)
    json.dump(meta, open(meta_path, "w"))
    say(event="job", job_id=job)
stage = {"run": "ingest", "resume": "ingest", "render-clip": "edit", "bootstrap": "bootstrap"}[kind]
say(event="progress", stage=stage, fraction=0.1, message="working")
for name in plan.get("finish_steps", []):
    data = {"title": "My talk", "media_path": meta["source"], "probe": {"duration_sec": 60, "width": 1920, "height": 1080}}
    json.dump({"stage": name, "schema_version": 1, "data": data}, open(os.path.join(folder, name + ".json"), "w"))
    say(event="progress", stage=name, fraction=1.0, message="done")
if plan.get("then"):
    say(event="progress", stage=plan["then"], fraction=0.3, message="working")
if plan.get("die"):
    sys.exit(3)
work(json.loads(json.dumps(plan.get("tree", {}))), folder, time.time() + plan.get("seconds", 60))
log("log.jsonl", what="ended", tag=tag, pid=os.getpid())
if kind in ("run", "resume"):
    meta["status"] = "done"
    json.dump(meta, open(meta_path, "w"))
say(event="result", ok=True, job_id=job)
