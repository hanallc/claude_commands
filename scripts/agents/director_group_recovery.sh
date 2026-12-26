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

# Skip only when no work waits. A read or interpreter failure requires the full scan.
if python3 -IS 2>/dev/null <<'PY'
import json, os, sys, time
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
courier = state + "/staff/staff."
if os.path.exists(courier + "index.fault.json") or (os.path.exists(courier + "index.json")
        and os.stat(courier + "index.json").st_mtime_ns < os.stat(courier + "json").st_mtime_ns):
    sys.exit(1)
for name in entries(courier + "courier.due"):
    if not name.startswith("."):
        # The rule of _owes_notice in scripts/production/courier_index.py.
        due = courier + "courier.due/" + name
        with open(due, encoding="utf-8") as source:
            since, _ = source.read().split()
        since, last_start = float(since), os.stat(due).st_mtime
        if (time.time() - since) // 600 > max(0, (last_start - since) // 600):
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
