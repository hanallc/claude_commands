#!/usr/bin/env bash
# Wait for a possible tree change. Read the Git key only when file details change.
set +e
set -u

if [[ "${1:-}" == --stat ]]; then
    export LC_ALL=C TZ=UTC0
    if stat -c '%s' -- "$0" >/dev/null 2>&1; then
        exec xargs -0 stat -c '%f:%i:%s:%y:%z' -- < "$2"
    fi
    exec xargs -0 stat -f '%p:%i:%z:%.9Fm:%.9Fc' -- < "$2"
fi

script=$0
mode=${1:-}
shift
python=$1 tree=$2 start=$3 fired=$4 parent=$5 metadata=$6
shift 6

parent_alive() {
    kill -0 "$parent" 2>/dev/null || return 1
    local proc_stat
    if { IFS= read -r proc_stat < "/proc/$parent/stat"; } 2>/dev/null; then
        proc_stat=${proc_stat##*) }
        [[ "${proc_stat%% *}" != [ZX] ]] || return 1
    fi
}

check_tree() {
    parent_alive || return 3
    if [[ -r "$start.stat/values" ]] &&
        "$script" --stat "$start.stat/paths" > "$start.stat/current" 2>/dev/null &&
        cmp -s "$start.stat/values" "$start.stat/current"; then
        return 0
    fi
    "$python" "$tree" --watch-key --watch-finish "$start" "$fired" "$parent" "$@" < "$metadata"
    case $? in
        0) return 10 ;;
        3) return 3 ;;
        *) return 0 ;;
    esac
}

if [[ "$mode" == --check ]]; then
    check_tree "$@"
    exit $?
fi

IFS= read -r interval < "$start.interval" || exit 3
if (( BASH_VERSINFO[0] >= 4 )) && [[ "$OSTYPE" != darwin* ]]; then
    exec 69<> <(:)
    builtin_pause=1
else
    builtin_pause=0
fi
child_pid=
stopping=0
if (( builtin_pause )); then
    trap 'stopping=1; printf "\n" >&69' INT HUP TERM
else
    trap 'stopping=1' INT HUP TERM
fi
stop_child_group() {
    if [[ -n "$child_pid" ]]; then
        "${script%/*}/../lib/py" "${script%/*}/../lib/process_group.py" "$child_pid" KILL 2>/dev/null || :
    fi
}
trap 'stop_child_group' EXIT

collect_child() {
    child_pid=$!
    (( ! stopping )) || exit 0
    wait "$child_pid" 2>/dev/null
    local status=$?
    (( ! stopping )) || exit 0
    if (( status > 128 )); then stop_child_group; fi
    child_pid=
    return "$status"
}

# Give each check a separate process group.
set -m
while (( ! stopping )) && parent_alive; do
    (
        set +m
        check_tree "$@"
    ) &
    collect_child
    case $? in
        10) exit 0 ;;
        3) exit 3 ;;
    esac
    (( ! stopping )) || exit 0
    if (( builtin_pause )); then
        read -r -t "$interval" -u 69 _ 2>/dev/null
    else
        # Bash 3.2 accepts only whole seconds for read -t.
        sleep "$interval" &
        collect_child
    fi
done
(( ! stopping )) && exit 3
exit 0
