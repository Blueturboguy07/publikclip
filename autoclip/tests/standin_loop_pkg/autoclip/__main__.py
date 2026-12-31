"""Harmless stand-in `python -m autoclip loop --home ...` process for tests."""
import os
import sys
import time

print("READY", flush=True)
if os.environ.get("AUTOCLIP_STANDIN_WAIT_STDIN") == "1":
    try:
        sys.stdin.read()
    except Exception:
        pass
else:
    time.sleep(120)
