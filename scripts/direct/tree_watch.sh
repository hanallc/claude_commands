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
exec {check_fd}<> <(:)
check_pid=
stopping=0
trap 'stopping=1; printf "\n" >&"$check_fd"' INT HUP TERM
trap 'if [[ -n "$check_pid" ]]; then kill -KILL -- "-$check_pid" 2>/dev/null; fi' EXIT

# Give each check a separate process group. Use the pipe to detect parent exit during a check.
set -m
while (( ! stopping )) && parent_alive; do
    (
        set +m
        check_tree "$@"
        printf '%s\n' "$?" >&"$check_fd"
    ) &
    check_pid=$!
    while (( ! stopping )); do
        IFS= read -r -t "$interval" -u "$check_fd" status && break
        parent_alive || exit 3
    done
    (( ! stopping )) || exit 0
    wait "$check_pid" 2>/dev/null
    (( ! stopping )) || exit 0
    check_pid=
    case "$status" in
        10) exit 0 ;;
        3) exit 3 ;;
    esac
    (( ! stopping )) || exit 0
    read -r -t "$interval" -u "$check_fd" _ 2>/dev/null
done
(( ! stopping )) && exit 3
exit 0
