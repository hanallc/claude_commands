#!/bin/sh
# Wait for one detached command and invoke its completion handler.
record=$1
delay=$2
script=${0%/*}/detached_runs.py
python=${0%/*}/../lib/py
finish_script=$script
finish_python=$python
if [ -n "${DETACHED_FINISH_SOURCE_ROOT:-}" ]; then
    finish_script=$DETACHED_FINISH_SOURCE_ROOT/scripts/agents/detached_runs.py
    finish_python=$DETACHED_FINISH_SOURCE_ROOT/scripts/lib/py
fi
unset DETACHED_FINISH_SOURCE_ROOT
child=
stopped=
timer=
timed_out=

stop_command() {
    stopped=$1
    trap '' TERM INT HUP
    [ -n "$child" ] && [ -z "$timer" ] || return 0
    stop_grace=$("$python" "${0%/*}/../lib/conf.py" get shutdown stop_grace_seconds) || stop_grace=0
    "$python" "${0%/*}/../lib/process_group.py" "$child" TERM 2>/dev/null ||
        kill -TERM "$child" 2>/dev/null || :
    (
        sleep "$stop_grace" &
        sleeper=$!
        trap 'kill -TERM "$sleeper" 2>/dev/null || :; exit 0' TERM
        wait "$sleeper"
        kill -ALRM "$$" 2>/dev/null
    ) &
    timer=$!
}

kill_command() {
    [ -n "$stopped" ] && [ -n "$child" ] || return 0
    "$python" "${0%/*}/../lib/process_group.py" "$child" KILL 2>/dev/null ||
        kill -KILL "$child" 2>/dev/null || return 0
    timed_out=137
}

trap 'stop_command 143' TERM
trap 'stop_command 130' INT
trap 'stop_command 129' HUP
trap 'kill_command' ALRM

accept_status=0
if [ -n "${VERIFY_SUPERVISOR_READY_FD:-}" ]; then
    "$python" "$script" accept-pin || accept_status=$?
    unset VERIFY_SUPERVISOR_READY_FD
    if [ "$accept_status" -ne 0 ] && [ ! -f "${VERIFY_SCRIPT_PIN:-}/.detached" ]; then
        exit "$accept_status"
    fi
fi

run_command() {
    if [ -n "$stopped" ]; then
        status=$stopped
    elif [ "$accept_status" -ne 0 ]; then
        status=$accept_status
    else
        "$python" "$script" launch-command "$record" "$@" &
        child=$!
        if [ -n "$stopped" ]; then stop_command "$stopped"; fi
        wait "$child"
        status=$?
        if [ -n "$stopped" ] && [ -z "$timed_out" ]; then
            # A trapped signal can interrupt wait before the child exits.
            wait "$child"
            waited=$?
            if [ "$waited" -ne 127 ]; then status=$waited; fi
        fi
        child=
        if [ -n "$timer" ]; then
            kill -TERM "$timer" 2>/dev/null || :
            wait "$timer" 2>/dev/null || :
            timer=
        fi
        if [ -n "$timed_out" ]; then status=$timed_out; fi
    fi
    tmp=$(mktemp "${record%.json}.exit.XXXXXX") || exit 1
    if ! printf '%s\n' "$status" > "$tmp" || ! mv -f "$tmp" "${record%.json}.exit"; then
        rm -f "$tmp"
        exit 1
    fi
}

finish() (
    unset VERIFY_PY_ENTRY
    if [ -n "$stopped" ]; then set -- "$@" --signaled; fi
    exec "$finish_python" "$finish_script" finish "$record" "$@"
)

run_command
first=--first-attempt
while :; do
    if [ -n "$first" ]; then finish "$first"; else finish; fi
    status=$?
    case "$status" in
        0|78) exit "$status" ;;  # Success or unusable configuration.
        79)  # Retry the command without a scope.
            first=
            run_command --unscoped
            ;;
        80) exit 1 ;;  # Completion failed.
        81) : ;;  # Retry completion at once.
        *) sleep "$delay" ;;
    esac
done
