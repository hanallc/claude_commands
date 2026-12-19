#!/usr/bin/env bash
# Wait for a process or a user unit to end, with no python process alive during the wait.
# A tool that must wait replaces itself with this file (exec), so the waiting process keeps the
# pid of the tool. The file uses bash builtins between checks. It starts a short process only
# for --unit and --step. config/waits.conf wait_memory_limit_kb is its memory limit.
# The waiter installs its stop traps before it parses arguments or opens the pause pipe.
#
# Usage: wait.sh --interval SECONDS [--pid PID] [--unit NAME] [--follow FILE] [--step COMMAND]
#                [--on-stop COMMAND] [--finish COMMAND]
#   --pid PID         wait until the process PID ends.
#   --unit NAME       wait until the user unit NAME is not active.
#   --follow FILE     print each new line of FILE to standard output at each check.
#   --step COMMAND    run COMMAND at each check. A status other than 0 ends the wait.
#   --on-stop COMMAND run COMMAND once at TERM, INT or HUP. Then the wait continues to the end.
#   --finish COMMAND  replace this process with COMMAND at the end (exec).
# A COMMAND is one string in shell words, for example from python shlex.join.
# COMMAND gets WAIT_END: "ended", "stopped INT", "stopped HUP", "stopped TERM" or "step <status>".
# The --on-stop COMMAND gets WAIT_END "stopped <signal>". After a stop, the end stays "stopped <signal>".
# With no --finish, the exit status is 0 after "ended", 128 plus the signal number after "stopped"
# and the step status after "step".
stop_requested="" pause_fd=""
request_stop() {
    [[ -n "$stop_requested" ]] || stop_requested="$1"
    # The newline ends a timed read that Bash would continue after the trap.
    if [[ -n "$pause_fd" ]]; then
        printf '\n' >&"$pause_fd"
    fi
}
trap 'request_stop INT' INT
trap 'request_stop HUP' HUP
trap 'request_stop TERM' TERM
set -u

interval="" pid="" unit="" follow="" step="" on_stop="" finish=""
while (( $# )); do
    case "$1" in
        --interval) interval="$2" ;;
        --pid) pid="$2" ;;
        --unit) unit="$2" ;;
        --follow) follow="$2" ;;
        --step) step="$2" ;;
        --on-stop) on_stop="$2" ;;
        --finish) finish="$2" ;;
        *) printf 'wait.sh: unknown argument %q\n' "$1" >&2; exit 2 ;;
    esac
    (( $# >= 2 )) || { printf 'wait.sh: %s needs a value\n' "$1" >&2; exit 2; }
    shift 2
done
if [[ -z "$interval" || -z "$pid$unit$step" ]]; then
    printf 'wait.sh: give --interval and at least one of --pid, --unit or --step\n' >&2
    exit 2
fi

stopped=0
# read -t on a pipe with no data is a sleep with no process.
exec {pause_fd}<> <(:)

follow_fd=""
follow_rest=""
print_new_lines() {
    [[ -n "$follow" ]] || return 0
    if [[ -z "$follow_fd" ]]; then
        [[ -r "$follow" ]] || return 0
        exec {follow_fd}< "$follow"
    fi
    local line
    while IFS= read -r -u "$follow_fd" line; do
        printf '%s%s\n' "$follow_rest" "$line"
        follow_rest=""
    done
    # A line with no newline yet stays until its end arrives.
    follow_rest+="$line"
}

watch_alive() {
    if [[ -n "$pid" ]]; then
        kill -0 "$pid" 2>/dev/null || return 1
        local pid_stat
        if { IFS= read -r pid_stat < "/proc/$pid/stat"; } 2>/dev/null; then
            pid_stat=${pid_stat##*) }
            [[ "${pid_stat%% *}" != [ZX] ]] || return 1
        fi
    fi
    if [[ -n "$unit" ]] && ! systemctl --user --quiet is-active "$unit"; then
        return 1
    fi
    return 0
}

handle_stop_request() {
    if [[ -n "$stop_requested" ]] && (( ! stopped )); then
        stopped=1
        end="stopped $stop_requested"
        case "$stop_requested" in
            HUP) status=129 ;;
            INT) status=130 ;;
            *) status=143 ;;
        esac
        if [[ -n "$on_stop" ]]; then
            WAIT_END="$end" eval "$on_stop"
        fi
    fi
}

end="ended"
status=0
while :; do
    handle_stop_request
    print_new_lines
    if [[ -n "$step" ]]; then
        eval "$step"
        step_status=$?
        if (( step_status )); then
            if (( ! stopped )); then
                end="step $step_status"
                status=$step_status
            fi
            break
        fi
    fi
    if [[ -n "$pid$unit" ]] && ! watch_alive; then
        break
    fi
    read -r -t "$interval" -u "$pause_fd" _ 2>/dev/null
done
print_new_lines
[[ -z "$follow_rest" ]] || printf '%s\n' "$follow_rest"

# Handle stops without the pause pipe until exec replaces this shell.
finish_stop() {
    [[ -n "$stop_requested" ]] || stop_requested="${1:-}"
    handle_stop_request
    export WAIT_END="$end"
}
trap 'finish_stop INT' INT
trap 'finish_stop HUP' HUP
trap 'finish_stop TERM' TERM
finish_stop
exec {pause_fd}<&-
[[ -z "$follow_fd" ]] || exec {follow_fd}<&-
if [[ -n "$finish" ]]; then
    eval "exec $finish"
fi
exit "$status"
