#!/bin/sh
# A timer with a staff ID hands its retries to the scan.
set -u
agents=${0%/*}
case ${1-} in
    '') echo 'Usage: director_group_recovery.sh --retry | --scan | STAFF-ID' >&2; exit 2 ;;
    --retry) ;;
    --scan) exec "$agents/../lib/py" "$agents/shutdown.py" _scan-director-groups ;;
    *) exec "$agents/../lib/py" "$agents/shutdown.py" _recover-director-groups "$1" ;;
esac

# Skip only a known empty batch. A read or interpreter failure requires the full scan.
if python3 -IS 2>/dev/null <<'PY'
import json, os, sys
state = os.path.expanduser("~/.local/state")
def entries(folder):
    try:
        return os.listdir(folder)
    except FileNotFoundError:
        return ()
if any(name.endswith(".json") for name in entries(os.environ.get("SHUTDOWN_STATE_DIR", state + "/shutdown") + "/retire-worktrees")):
    sys.exit(1)
if any(name.startswith("staff_") and name.endswith(".jsonl") for name in entries((os.getenv("XDG_STATE_HOME") or state) + "/message/queue")):
    sys.exit(1)
folder = state + "/adhoc_review/.batches"
for name in entries(folder):
    if name.startswith("director:") and name.endswith(".json"):
        with open(folder + "/" + name, encoding="utf-8") as source:
            batch = json.load(source)
        if (not isinstance(batch, dict) or "typed_at" not in batch or batch.get("messages") != [] or batch.get("paused") != []
                or batch.get("releasing") is not None or batch.get("timer") is not None
                or not isinstance(batch.get("generation", {}), dict) or batch.keys() - {
                    "typed_at", "messages", "releasing", "ready", "timer", "paused", "wait", "generation", "director_owner"}):
            sys.exit(1)
PY
then
    exit 0
fi
exec "$agents/../lib/py" "$agents/shutdown.py" _retry-director-groups
