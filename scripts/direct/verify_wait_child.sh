#!/usr/bin/env bash
# Report the child PID and keep its exit status after Verify execs.
set -u

status_file=$1
separate_group=$2
output_fd=$3
error_fd=$4
shift 4

if [[ "$separate_group" == 1 ]]; then set -m; else set +m; fi
(
    eval "exec $output_fd>&- $error_fd>&-"
    exec "$@"
) <&0 >&"$output_fd" 2>&"$error_fd" &
child_pid=$!
set +m
printf '%s\n' "$child_pid"
exec 1>&-
eval "exec $output_fd>&- $error_fd>&-"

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
