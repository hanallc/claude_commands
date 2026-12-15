#!/usr/bin/env bash
# Report the child PID and keep its exit status after Verify execs.
verify_wait_interval=0.05
if [[ "${BASH_SOURCE[0]}" != "$0" && "${COPIES_WAIT_SUPERVISOR_ENTRY:-0}" != 1 ]]; then return; fi
if [[ "${COPIES_WAIT_SUPERVISOR_ENTRY:-0}" == 1 ]]; then
    # The copy owner forwards stop signals to the command. Keep its supervisor alive for the status.
    trap ':' INT HUP TERM
fi
unset COPIES_WAIT_SUPERVISOR_ENTRY
set -u

owner_pid="" owner_start=""
if [[ "${1:-}" == --watch-owner ]]; then
    owner_pid=$2 owner_start=$3
    shift 3
fi

status_file=$1
separate_group=$2
output_fd=$3
error_fd=$4
shift 4

if [[ "$separate_group" == 1 ]]; then set -m; else set +m; fi
(
    eval "exec $output_fd>&- $error_fd>&-"
    if [[ -n "$owner_pid" ]]; then trap - QUIT; fi
    exec env --default-signal=INT "$@"
) <&0 >&"$output_fd" 2>&"$error_fd" &
child_pid=$!
set +m
if [[ -v copies_wait_close_fds ]]; then
    for close_fd in "${copies_wait_close_fds[@]}"; do
        exec {close_fd}>&-
    done
fi
printf '%s\n' "$child_pid"
exec 1>&-
eval "exec $output_fd>&- $error_fd>&-"

if [[ -n "$owner_pid" ]]; then
    owner_alive() {
        local owner_stat
        local -a owner_fields
        kill -0 "$owner_pid" &&
            IFS= read -r owner_stat < "/proc/$owner_pid/stat" || return 1
        read -r -a owner_fields <<< "${owner_stat##*) }"
        [[ "${owner_fields[19]:-}" == "$owner_start" && "${owner_fields[0]:-}" != [ZX] ]]
    }
    exec {pause_fd}<> <(:)
    child_target=$child_pid
    if [[ "$separate_group" == 1 ]]; then child_target=-$child_pid; fi
    while kill -0 "$child_pid" 2>/dev/null; do
        if ! owner_alive 2>/dev/null; then
            kill -TERM -- "$child_target" 2>/dev/null || true
            break
        fi
        read -r -t "$verify_wait_interval" -u "$pause_fd" _ 2>/dev/null || true
    done
    exec {pause_fd}<&-
fi

status=0
wait "$child_pid" 2>/dev/null || status=$?
if [[ -n "${VERIFY_GROUP_WAIT_PY:-}" ]]; then
    "$VERIFY_GROUP_WAIT_PY" "$VERIFY_GROUP_WAIT_SCRIPT" wait-group "$child_pid" ||
        printf 'verify.sh: the step group wait for group %s failed with status %s\n' "$child_pid" "$?" >&2
fi
if printf '%d\n' "$status" > "$status_file.new"; then
    mv -f -- "$status_file.new" "$status_file" || true
fi
exit "$status"
