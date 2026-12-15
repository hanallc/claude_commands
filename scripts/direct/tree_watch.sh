#!/usr/bin/env bash
# Wait for a possible tree change. Read the Git key only when file details change.
set -u

if [[ "${1:-}" == --stat ]]; then
    export LC_ALL=C TZ=UTC0
    if stat -c '%s' -- "$0" >/dev/null 2>&1; then
        exec xargs -0 stat -c '%f:%i:%s:%y:%z' -- < "$2"
    fi
    exec xargs -0 stat -f '%p:%i:%z:%.9Fm:%.9Fc' -- < "$2"
fi

script=$0
direct=${script%/*}
if [[ "${1:-}" == --finish ]]; then
    case "${WAIT_END:-}" in
        "step 10") exit 0 ;;
        *) exit 3 ;;
    esac
fi

mode=${1:-}
shift
python=$1 tree=$2 start=$3 fired=$4 parent=$5 metadata=$6
shift 6
if [[ "$mode" == --check ]]; then
    kill -0 "$parent" 2>/dev/null || exit 3
    if [[ -r "$start.stat/values" ]] &&
        "$script" --stat "$start.stat/paths" > "$start.stat/current" 2>/dev/null &&
        cmp -s "$start.stat/values" "$start.stat/current"; then
        exit 0
    fi
    "$python" "$tree" --watch-key --watch-finish "$start" "$fired" "$parent" "$@" < "$metadata"
    case $? in
        0)
            if [[ "${VERIFY_TREE_WATCH_NOTIFY:-}" == 1 ]]; then kill -USR2 "$parent" 2>/dev/null || :; fi
            exit 10
            ;;
        3) exit 3 ;;
        *) exit 0 ;;
    esac
fi

interval=${VERIFY_TREE_WATCH_S:-5}
if [[ ! "$interval" =~ ^([0-9]+([.][0-9]*)?|[.][0-9]+)$ || ! "$interval" =~ [1-9] ]]; then
    interval=5
fi
printf -v step '%q ' "$script" --check "$python" "$tree" "$start" "$fired" "$parent" "$metadata" "$@"
printf -v finish '%q ' "$script" --finish
exec "$direct/../lib/wait.sh" --interval "$interval" --pid "$parent" --step "$step" \
    --on-stop 'exit 0' --finish "$finish"
