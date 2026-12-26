# Wait for the queue place of a scoped cargo step in Bash, with no Python process alive before the grant (List 2710).
# queue_place.py replaces itself with Bash (exec): bash -s -- queue_place.py -- PROGRAM..., with BASH_ENV naming
# this file. So the waiter keeps its pid, its start time and its queue_place.py command line, and the Kill route
# still knows it. Bash reads this file at its start and never reads standard input: wait.sh ends with exec or exit.
#
# QUEUE_PLACE_ADMIT names a file that holds the wait.sh arguments, each one ended by a NUL byte. QUEUE_PLACE_WAIT_SH
# names wait.sh. wait.sh runs queue_place.py place-once when a new ask can help (queue_place_step.sh). At the end it
# runs the --finish command, queue_place.py --place-resume, which starts the program in the place of the grant.
unset BASH_ENV
admit_arguments=${QUEUE_PLACE_ADMIT:-} wait_script=${QUEUE_PLACE_WAIT_SH:-}
unset QUEUE_PLACE_ADMIT QUEUE_PLACE_WAIT_SH
if [[ -z "$admit_arguments" || -z "$wait_script" ]]; then
    printf 'queue place: QUEUE_PLACE_ADMIT or QUEUE_PLACE_WAIT_SH is missing\n' >&2
    exit 1
fi
mapfile -d '' -t admit_words < "$admit_arguments" || { printf 'queue place: cannot read %s\n' "$admit_arguments" >&2; exit 1; }
set -- "${admit_words[@]}"
unset admit_words admit_arguments
source "$wait_script"
exit 1
