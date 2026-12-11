#!/bin/sh
# Wait for one detached command and invoke its completion handler.
record=$1
delay=$2
script=${0%/*}/detached_runs.py
python=${0%/*}/../lib/py
child=
stopped=

stop_command() {
    stopped=$1
    trap '' TERM INT HUP
    if [ -n "$child" ]; then
        kill -TERM "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null || :
    fi
}

trap 'stop_command 143' TERM
trap 'stop_command 130' INT
trap 'stop_command 129' HUP

if [ -n "${VERIFY_SUPERVISOR_READY_FD:-}" ]; then
    "$python" "$script" accept-pin || exit "$?"
    unset VERIFY_SUPERVISOR_READY_FD
fi

run_command() {
    if [ -n "$stopped" ]; then
        status=$stopped
    else
        "$python" "$script" launch-command "$record" "$@" &
        child=$!
        if [ -n "$stopped" ]; then stop_command "$stopped"; fi
        wait "$child"
        status=$?
        if [ -n "$stopped" ]; then
            # A trapped signal can interrupt wait before the child exits.
            wait "$child"
            waited=$?
            if [ "$waited" -ne 127 ]; then status=$waited; fi
        fi
        child=
    fi
    tmp=$(mktemp "${record%.json}.exit.XXXXXX") || exit 1
    if ! printf '%s\n' "$status" > "$tmp" || ! mv -f "$tmp" "${record%.json}.exit"; then
        rm -f "$tmp"
        exit 1
    fi
}

finish() {
    if [ -n "$stopped" ]; then set -- "$@" --signaled; fi
    "$python" "$script" finish "$record" "$@"
}

run_command
first=--first-attempt
while :; do
    if [ -n "$first" ]; then finish "$first"; else finish; fi
    status=$?
    case "$status" in
        0|78) exit "$status" ;;
        79)
            first=
            run_command --unscoped
            ;;
        80) exit 1 ;;
        81) : ;;
        *) sleep "$delay" ;;
    esac
done
