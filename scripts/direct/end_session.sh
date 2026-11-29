#!/usr/bin/env bash
# end_session.sh — Mark this director's unit run finished.
#
# Usage: end_session.sh
#
# End and clean each run that this session directs.

# Keeps workers and app-servers while their unit director is live. Otherwise,
# pauses Codex workers and stops this run's servers after preserving queues.
# Removes only Claude workers no longer held by a unit or live director.
# Keeps the unit's standing trees and workspaces.
# Reports retained workspaces, Verify caches, Git checkouts, and Cargo targets.
# Ends tracked scratch tasks and protects live command working directories.
#
# UNIT_RUN_ROOT, set by tests, replaces both run roots for the scan.
#
# Safe to run when no run is active. The rest of the session directory is left
# alone; ledgers, heartbeat and worker logs stay readable after the run.

set -euo pipefail
UNIT_ENV_SHIM="${BASH_SOURCE[0]%/*}/../lib/unit_env.sh"
# shellcheck source=../lib/unit_env.sh
[[ ! -r "$UNIT_ENV_SHIM" ]] || source "$UNIT_ENV_SHIM"

# python3 goes through the repo shim, which picks an interpreter by VERSION
# rather than by path: the python3 on PATH is Apple 3.9 on the Mac, and this
# repo needs >= 3.12.
PY="${BASH_SOURCE[0]%/*}/../lib/py"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DIRECTOR_SESSION_ID="${CODEX_THREAD_ID:-${CLAUDE_CODE_SESSION_ID:-}}"
if [[ -z "${DIRECTOR_SESSION_ID}" ]]; then
  echo "No director session id in the environment; nothing to clear."
  exit 0
fi

# One Python process reads the run pointer, ends the runs and runs the cleanup.
exec "$PY" "${SCRIPT_DIR}/end_session.py"
