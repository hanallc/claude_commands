#!/bin/sh
# A timer with a staff ID hands its retries to the scan.
set -u

if [ "$#" -lt 1 ]; then
    printf '%s\n' 'Usage: director_group_recovery.sh --scan | STAFF-ID' >&2
    exit 2
fi

agents=${0%/*}
if [ "$1" = --scan ]; then
    exec "$agents/../lib/py" "$agents/shutdown.py" _scan-director-groups
fi

exec "$agents/../lib/py" "$agents/shutdown.py" _recover-director-groups "$1"
