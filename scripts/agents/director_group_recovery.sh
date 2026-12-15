#!/bin/sh
# Check the saved group paths for one director before starting recovery.
set -u

if [ "$#" -lt 1 ]; then
    printf '%s\n' 'Usage: director_group_recovery.sh STAFF-ID [GROUP-FILE ...]' >&2
    exit 2
fi

identity=$1
shift
for saved in "$@"; do
    if [ -e "$saved" ]; then
        agents=${0%/*}
        exec "$agents/../lib/py" "$agents/shutdown.py" _recover-director-groups "$identity"
    fi
done
