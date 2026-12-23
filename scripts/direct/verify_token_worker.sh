#!/usr/bin/env bash
# Use only the token wait functions and state from Verify.
set -u
state=$1 result=$2 started=$3 noted=$4 gate=$5
read -r -u "$gate" _ || exit 2
exec {gate}<&-

source "$state" || exit 2
rm -f -- "$state"
SECONDS=$(( TOKEN_WAIT_SECONDS + ${BASH_MONOSECONDS:-$EPOCHSECONDS} - TOKEN_WAIT_MONO ))

# Phase history uses short Python calls when the holder changes.
verify_helper() { "$PY" "$@"; }

token_end="" status=0
token_wait_loop
if ! token_wait_owner_alive; then
    token_end=orphan
    local_holder=""
    { IFS= read -r local_holder < "$BOARD_DIR/locks/cargo.d/holder_pid"; } 2>/dev/null || true
    if [[ "$local_holder" == "$TOKEN_OWNER_PID" ]]; then
        bash "$BOARD_HELPER" release "$BOARD_DIR" "$BOARD_SLOT" cargo --stopped-pid "$TOKEN_OWNER_PID" >/dev/null
    fi
fi
printf '%s %s %s\n' "$token_end" "$status" "$noted" > "$result"
if [[ "$token_end" == orphan ]]; then
    phase_wait_finish token
    token_wait_orphaned
fi
