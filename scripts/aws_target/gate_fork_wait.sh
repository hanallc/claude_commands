#!/usr/bin/env bash
# Wait for the exit status of a gate controller that the fork server started.
# gate_fork_waiter.py replaces itself with this file (exec) after the server accepts its request,
# so no Python process stays during the controller run (List 2710).
# The wait uses bash builtins only, so it keeps to config/waits.conf wait_memory_limit_kb.
#
# Usage: gate_fork_wait.sh STATUS_FD PYTHON MODULE [ARGUMENT...]
#   STATUS_FD  the status pipe. The server writes S at the start, then one byte with the exit code.
# A controller that ends after its start with no code gives status 1. A controller that ends
# before its start runs here: PYTHON -m MODULE ARGUMENT...
set -u
status_fd=$1 python=$2 module=$3
shift 3
# Read single bytes; with the NUL delimiter, a code of 0 ends the read with an empty value.
export LC_ALL=C
if IFS= read -r -n 1 -d '' -u "$status_fd" first && [[ "$first" == S ]]; then
    IFS= read -r -n 1 -d '' -u "$status_fd" code || exit 1
    [[ -n "$code" ]] || exit 0
    exit "$(printf '%d' "'$code")"
fi
exec {status_fd}<&-
printf 'Cloud gate fork server did not start the controller; the unit runs %s itself.\n' "$module" >&2
exec "$python" -m "$module" "$@"
