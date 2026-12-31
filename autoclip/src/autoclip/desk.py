"""What the app's home screen reads: the state of the posting bot, as one JSON object, with a local picture cache.

The bot runs on another PC and force-pushes a cleaned status.json to the branch pc-status of its private repo every few
minutes. This reads that file with the GitHub CLI and the sign-in it already holds on this computer. No token is read,
stored or printed here, and text from gh is never passed on: every failure is one of the fixed answers in PROBLEMS.

Run with python -m autoclip.desk.
The rules for what the numbers mean are in docs/INVARIANTS.md (OP1 onwards) and live in app/src/desk/model.ts.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import thumbnails

BRANCH = "pc-status"
FILE = "status.json"
TIMEOUT_S = 30.0

PROBLEMS = {
    "not_set_up": "No remote bot is set up.",
    "gh_missing": "The GitHub CLI (gh) is not installed on this computer.",
    "signed_out": "The GitHub CLI is not signed in. Run gh auth login in a terminal, then try again.",
    "no_access": "This GitHub sign-in cannot open the bot's private status file.",
    "offline": "GitHub could not be reached.",
    "bad_snapshot": "The bot's status file could not be read.",
}

# An app started from the Finder does not get the shell's PATH, so the usual install places are tried too.
GH_PLACES = ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", r"C:\Program Files\GitHub CLI\gh.exe")

Runner = Callable[[list[str]], "tuple[int, str, str]"]


def find_gh() -> str | None:
    return shutil.which("gh") or next((p for p in GH_PLACES if Path(p).is_file()), None)


def _run(argv: list[str]) -> tuple[int, str, str]:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(argv, capture_output=True, timeout=TIMEOUT_S, env=env, creationflags=flags,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "", ""
    except OSError:
        return 127, "", ""
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def remote_source() -> tuple[str, str] | None:
    """The repository and branch of a remote bot's status file, or None when none is set up:
    AUTOCLIP_STATUS_REPO, else $AUTOCLIP_HOME/remote.json {"repo": "owner/name", "branch": "..."}."""
    repo, branch = os.environ.get("AUTOCLIP_STATUS_REPO", ""), BRANCH
    if not repo:
        home = Path(os.environ.get("AUTOCLIP_HOME") or Path.home() / ".autoclip")
        try:
            data = json.loads((home / "remote.json").read_text(encoding="utf-8"))
            repo, branch = str(data.get("repo") or ""), str(data.get("branch") or BRANCH)
        except (OSError, ValueError, AttributeError):
            return None
    name = re.compile(r"[A-Za-z0-9._-]+")
    parts = repo.split("/")
    if len(parts) != 2 or not all(name.fullmatch(p) for p in parts) or not name.fullmatch(branch):
        return None
    return repo, branch


def _problem(code: str) -> dict[str, Any]:
    return {"ok": False, "source": "published", "error": code, "message": PROBLEMS[code]}


def read_published(run: Runner = _run, gh: str | None = None,
                   source: tuple[str, str] | None = None) -> dict[str, Any]:
    """{ok: true, source: "published", status: {...}} or {ok: false, error, message}."""
    source = source or remote_source()
    if source is None:
        return _problem("not_set_up")
    repo, branch = source
    gh = gh or find_gh()
    if gh is None:
        return _problem("gh_missing")
    started = time.monotonic()
    rc, out, err = run([gh, "api", "-H", "Accept: application/vnd.github.raw+json",
                        f"repos/{repo}/contents/{FILE}?ref={branch}"])
    if rc == 127:
        return _problem("gh_missing")
    if rc != 0:
        text = err.lower()
        if "gh auth login" in text or "http 401" in text or "bad credentials" in text:
            return _problem("signed_out")
        if "http 404" in text or "http 403" in text:
            return _problem("no_access")
        return _problem("offline")
    try:
        status = json.loads(out)
    except ValueError:
        return _problem("bad_snapshot")
    if not isinstance(status, dict) or not isinstance(status.get("time"), str):
        return _problem("bad_snapshot")
    thumbnails.attach_local(
        status, thumbnails.app_cache(), remote=f"https://github.com/{repo}.git",
        timeout=min(5.0, TIMEOUT_S - (time.monotonic() - started)),
        git_config=("-c", "credential.helper=", "-c", f"credential.helper=!{shlex.quote(gh)} auth git-credential"),
    )
    return {"ok": True, "source": "published", "status": status}


def main() -> int:
    print(json.dumps(read_published()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
