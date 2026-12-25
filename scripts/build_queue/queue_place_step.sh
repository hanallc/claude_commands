# One check of a placement wait: ask the queue only when a new ask can help (List 6283).
# wait.sh sources this file at each check. Between two asks, only shell builtins run. It works with Bash 3.2.
#
# Usage: source queue_place_step.sh LINE_FILE OUTAGE_FILE SECONDS COMMAND...
#   LINE_FILE    admission/episodes/<episode>, which the queue service writes; "" when the episode has no such file.
#   OUTAGE_FILE  present while an outage of the service continues.
#   SECONDS      the longest time between two asks.
#   COMMAND      queue_place.py place-once. A status other than 0 ends the wait.
#
# Only "waiting <kind>" promises that the service changes the line when the kind changes, or when the run must ask.
# With each other line, and with no line, each check asks. So does each check after a stop (stopped of wait.sh).
# SECONDS follows the clock of the machine. A wait longer than $3 means that the clock went back, so the check asks.
place_line=""
{ IFS= read -r place_line < "$1"; } 2>/dev/null
if [[ "$place_line" == "waiting "?* && "$place_line" == "${place_asked_line:-}" && ! -e "$2" ]] \
        && (( ! ${stopped:-0} && SECONDS < ${place_ask_at:-0} && ${place_ask_at:-0} - SECONDS <= $3 )); then
    return 0
fi
# The line from before the ask: a change during the ask starts the next ask.
place_asked_line=$place_line
place_ask_at=$((SECONDS + $3))
shift 3
"$@"
