#!/bin/sh
# Stands where the app looks for `uv`, and starts the REAL pipeline as its child, as uv does.
# `uv sync` (the first-run install) is a slow download here: a parent with a child that never ends.
world=$(cd "$(dirname "$0")/.." && pwd)
case " $* " in
  *"/autoclip "*) exit 0 ;;
  *" sync "*)
    echo x >> "$world/syncs"
    [ -e "$world/slow-sync" ] || exit 0
    /bin/sh -c 'while :; do sleep 0.2; done' "$world/downloading" & wait; exit 0 ;;
esac
while [ $# -gt 0 ] && [ "$1" != publikclip ]; do shift; done
shift
cd "$STOPTEST_PIPELINE" || exit 1
"$STOPTEST_PYTHON" -X "world=$world/" -m publikclip_pipeline.cli "$@" &
wait $!
