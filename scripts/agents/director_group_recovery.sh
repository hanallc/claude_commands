#!/bin/sh
# Start the scan or check the director's saved groups and mailbox.
set -u

if [ "$#" -lt 1 ]; then
    printf '%s\n' 'Usage: director_group_recovery.sh --scan | STAFF-ID' >&2
    exit 2
fi

agents=${0%/*}
if [ "$1" = --scan ]; then
    exec "$agents/../lib/py" "$agents/shutdown.py" _scan-director-groups
fi

identity=$1
groups=$HOME/.local/state/adhoc_review/.batches
mailbox=${XDG_STATE_HOME:-"$HOME/.local/state"}/message/queue/staff_$identity.jsonl
recover() {
    exec "$agents/../lib/py" "$agents/shutdown.py" _recover-director-groups "$identity"
}

if [ -e "$mailbox" ] || { [ -e "$groups" ] && { [ ! -d "$groups" ] || [ ! -r "$groups" ] || [ ! -x "$groups" ]; }; }; then
    recover
fi
for saved in "$groups"/director:*.json; do
    if [ -e "$saved" ] || [ -L "$saved" ]; then
        recover
    fi
done
