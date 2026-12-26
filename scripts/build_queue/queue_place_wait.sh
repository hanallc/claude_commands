# Hold a queue place while its scoped program runs, with no Python process alive during the run (List 2710).
# QueuePlace.wait_in_shell replaces the holder with Bash (exec): bash -s -- queue_place.py -- PROGRAM..., with
# BASH_ENV naming this file. So the holder keeps its pid, its start time and its queue_place.py command line.
# Bash reads this file at its start and never reads standard input: each path ends with exec.
#
# QUEUE_PLACE_WAIT names the place folder. Its shell-wait.state gives command, record, sidecar, peak_file,
# wave_file, sample_seconds, stop_seconds and wave_seconds. QUEUE_PLACE_PYTHON is the Python that ends the place.
# The holder starts the program, waits for its ownership record, and waits for its end. A second Bash
# process samples anon plus shmem of the scope into the peak file and the near-peak wave file, as
# QueuePlace.observe does. Both use Bash builtins between samples, so each keeps to
# config/waits.conf wait_memory_limit_kb. At the end the holder runs queue_place.py --shell-wait-end
# FOLDER CHILD KIND VALUE (exec), which stops the scope and releases the reservation.
stop=""
pause_fd=""
request_stop() {
    [[ -n "$stop" ]] || stop=$1
    # The newline ends a timed read that Bash would continue after the trap.
    [[ -z "$pause_fd" ]] || printf '\n' >&"$pause_fd"
}
trap 'request_stop INT' INT
trap 'request_stop HUP' HUP
trap 'request_stop TERM' TERM
set -u
unset BASH_ENV
queue_place=$1 folder=${QUEUE_PLACE_WAIT:-} python=${QUEUE_PLACE_PYTHON:-}
unset QUEUE_PLACE_WAIT QUEUE_PLACE_PYTHON
child=0 sampler_fd="" sampler_pid=""

finish() {
    trap '' INT HUP TERM
    if [[ -n "$sampler_fd" ]]; then
        exec {sampler_fd}>&-
        wait "$sampler_pid" 2>/dev/null
    fi
    [[ -z "$pause_fd" ]] || exec {pause_fd}<&-
    trap - INT HUP TERM
    exec "$python" "$queue_place" --shell-wait-end "$folder" "$child" "$1" "$2"
}

publish() {
    printf '%s\n' "$2" > "$1.tmp" && mv -f -- "$1.tmp" "$1"
}

# Sample until standard input ends: QueuePlace.observe in Bash.
sample_scope() {
    local scope="" key value anon shmem use peak=0 wave_at=0 now status
    while :; do
        [[ -n "$scope" ]] || { IFS= read -r scope < "$sidecar"; } 2>/dev/null || scope=""
        anon="" shmem=""
        if [[ -n "$scope" ]]; then
            while read -r key value; do
                case "$key" in
                    anon) anon=$value ;;
                    shmem) shmem=$value ;;
                esac
            done 2>/dev/null < "$scope/memory.stat"
        fi
        if [[ -n "$anon" && -n "$shmem" ]]; then
            use=$(( anon + shmem )) now=$EPOCHSECONDS
            if (( use > peak )); then
                peak=$use
                publish "$peak_file" "$peak"
                publish "$wave_file" "$peak $now"
                wave_at=$now
            elif (( peak && use * 2 >= peak && now - wave_at >= wave_seconds )); then
                publish "$wave_file" "$peak $now"
                wave_at=$now
            fi
        fi
        status=0
        IFS= read -r -t "$sample_seconds" _ || status=$?
        (( status > 128 )) || return 0
    done
}

[[ -n "$folder" && -n "$python" ]] || { printf 'queue place: QUEUE_PLACE_WAIT or QUEUE_PLACE_PYTHON is missing\n' >&2; exit 1; }
source "$folder/shell-wait.state" || finish unstarted 1
# An asynchronous command starts with SIGINT and SIGQUIT ignored; the program gets the defaults, as with Popen.
# It starts before this file opens its pipes, so the program gets none of them.
( trap - INT QUIT HUP TERM; exec "${command[@]}" ) &
child=$!
# read -t on a pipe with no data is a sleep with no process.
exec {pause_fd}<> <(:)
exec {sampler_fd}> >(sample_scope)
sampler_pid=$!
# As in QueuePlace.popen, a stop waits stop_seconds for the program to publish its ownership.
stop_at=""
until [[ -e "$record" ]]; do
    if [[ -n "$stop" ]]; then
        [[ -n "$stop_at" ]] || stop_at=$(( EPOCHSECONDS + stop_seconds ))
        (( EPOCHSECONDS <= stop_at )) || finish stopped "$stop"
    fi
    if ! kill -0 "$child" 2>/dev/null; then
        [[ -e "$record" ]] && break
        wait "$child"
        finish unstarted "$?"
    fi
    IFS= read -r -t "$sample_seconds" -u "$pause_fd" _
done
while :; do
    [[ -z "$stop" ]] || finish stopped "$stop"
    status=0
    wait "$child" || status=$?
    # A trap ends the wait early and sets stop; the next pass sees it.
    [[ -n "$stop" ]] || finish status "$status"
done
