#!/bin/sh
# Wait for one command and publish its exit status.
record=$1
delay=$2
report=$DETACHED_WAIT_REPORT
release=$DETACHED_WAIT_RELEASE
watch=$DETACHED_WAIT_WATCH
done_fd=$DETACHED_WAIT_DONE
case "$report:$release:$watch:$done_fd" in
    :*|*:|*[!0-9:]*) exit 2 ;;
esac
direct=$DETACHED_WAIT_COMMAND
scoped=$DETACHED_SCOPED_COMMAND
finish=$DETACHED_FINISH_COMMAND
signal_note=$DETACHED_WAIT_SIGNAL
# Python starts this waiter with LC_ALL=C. The finish launcher gets the caller's LC_ALL back.
locale=$DETACHED_WAIT_LOCALE
unset DETACHED_WAIT_SIGNAL DETACHED_WAIT_REPORT DETACHED_WAIT_RELEASE DETACHED_WAIT_COMMAND DETACHED_SCOPED_COMMAND DETACHED_FINISH_COMMAND
unset DETACHED_WAIT_WATCH DETACHED_WAIT_DONE DETACHED_WAIT_LOCALE

child=
stopped=
launcher=
if command -v setsid >/dev/null; then
    launcher=setsid
else
    set -m
fi

stop_command() {
    stopped=$1
    trap '' TERM INT HUP
    : > "$signal_note"
}

trap 'stop_command 143' TERM
trap 'stop_command 130' INT
trap 'stop_command 129' HUP

run_command() {
    if [ -n "$stopped" ]; then
        status=$stopped
        return
    fi
    (
        exec <&"$release" >&"$report"
        eval "exec $release<&- $report>&- $watch<&- $done_fd>&-"
        DETACHED_WAIT_LOCALE=$locale
        export DETACHED_WAIT_LOCALE
        if [ -n "$launcher" ]; then
            exec "$launcher" "$@"
        fi
        exec "$@"
    ) &
    child=$!
    if [ -n "$stopped" ]; then stop_command "$stopped"; fi
    # In bash 5.3, wait -n with a pid returns the same status without a 512 KiB table.
    wait -n "$child"
    status=$?
    if [ -n "$stopped" ]; then
        # A signal can interrupt wait before the command exits.
        wait -n "$child"
        waited=$?
        if [ "$waited" -ne 127 ]; then status=$waited; fi
    fi
    child=
}

# The start process admits the workload only after it verifies the scope.
# Python quotes the scoped command for this shell. A failed scope runs no workload.
if [ -n "$scoped" ]; then
    eval "run_command $scoped"
fi
if [ -z "$stopped" ] && [ ! -f "${record%.json}.run-slice" ]; then
    eval "run_command $direct"
elif [ -z "${status+x}" ]; then
    status=$stopped
fi
eval "exec $release<&- $report>&-"
umask 077
# The shell writes the status itself. A program here, such as mv, would add its memory to the finisher's.
# A reader treats an empty file as no saved status.
printf '%s\n' "$status" > "${record%.json}.exit" || exit 1

# Start the machine launcher after the waiter exits.
waiter=$$
(
    eval "exec $done_fd>&-"
    IFS= read -r unused <&"$watch" || :
    eval "exec $watch<&-"
    while kill -0 "$waiter" 2>/dev/null; do
        if [ -r "/proc/$waiter/stat" ]; then
            { IFS= read -r row < "/proc/$waiter/stat"; } 2>/dev/null || break
            case ${row##*) } in Z\ *) break ;; esac
        fi
        sleep "$delay"
    done
    case $locale in
        unset) unset LC_ALL ;;
        set:*) LC_ALL=${locale#set:} ;;
    esac
    # Retry FINISH_RETRY once. The first attempt releases its locks before the delay.
    eval "set -- $finish"
    "$@"
    status=$?
    if [ "$status" -ne 75 ]; then exit "$status"; fi
    sleep "$delay"
    exec "$@"
) &
exit 0
