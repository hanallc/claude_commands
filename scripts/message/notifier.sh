#!/usr/bin/env zsh
# Schedule messages to live Claude sessions. The declared job runs `tick`.

setopt no_unset pipe_fail extended_glob
zmodload zsh/datetime
zmodload zsh/system
zmodload zsh/zselect

SCRIPT=${0:A}
PY=${SCRIPT:h:h}/lib/py
SEND=${SCRIPT:h}/send.py
SESSIONS=${SCRIPT:h}/sessions.py
STATE_DIR=${NOTIFIER_STATE_DIR:-$HOME/.local/state/notifier}
SESSIONS_DIR=${NOTIFIER_SESSIONS_DIR:-$HOME/.claude/sessions}
NOW=${NOTIFIER_NOW_EPOCH:-$EPOCHSECONDS}
# send.py's live emergency pushes with a --clears-when check; each tick runs `send.py clear-check`
# while the file exists. A tick on another notifier state (a test) reads only NOTIFIER_EMERGENCIES.
if [[ -n ${NOTIFIER_STATE_DIR:-} ]]; then
  EMERGENCIES=${NOTIFIER_EMERGENCIES:-}
else
  EMERGENCIES=${XDG_STATE_HOME:-$HOME/.local/state}/message/emergencies.json
fi

die() { print -u2 -r -- "notifier.sh: $*"; exit 2 }
usage() { die 'usage: notifier.sh new <instance> --every <min> (--run <cmd> | --to <target> (--command <text> | --prompt scheduled)) [--test-role <kind>] [--from <sender>] [--check <cmd>] [--hold] [--aligned] [--timeout <s>]; start|resume|stop|pause|unpause|status|fire|restart|remove|health <instance>; interval <instance> <min>; align <instance> on|off; status|tick' }

[[ $NOW == <0-> ]] || die "invalid clock: $NOW"

valid_name() { [[ $1 =~ '^[A-Za-z0-9][A-Za-z0-9._-]*$' ]] || usage }
valid_minutes() { [[ $1 == <1-> ]] || die "minutes must be a whole number above 0: $1" }
instance_dir() { print -r -- "$STATE_DIR/$1" }
require_instance() { [[ -d $STATE_DIR/$1 && -r $STATE_DIR/$1/conf && -r $STATE_DIR/$1/state ]] || { print -u2 -r -- "no such instance: $1"; return 1; } }

# The caller owns the instance lock. zsh's dynamic scope gives these helpers
# the caller's conf, state and dir variables.
read_conf() {
  conf=()
  local line
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line == *=* ]] && conf[${line%%=*}]=${line#*=}
  done < "$dir/conf"
}

read_state() {
  state=()
  local line
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line == *=* ]] && state[${line%%=*}]=${line#*=}
  done < "$dir/state"
}

write_conf() {
  local tmp="$dir/conf.$$.$RANDOM"
  {
    print -r -- "TARGET=${conf[TARGET]}"
    print -r -- "EVERY=${conf[EVERY]}"
    [[ -n ${conf[COMMAND]:-} ]] && print -r -- "COMMAND=${conf[COMMAND]}"
    [[ -n ${conf[PROMPT]:-} ]] && print -r -- "PROMPT=${conf[PROMPT]}"
    [[ -n ${conf[TEST_ROLE]:-} ]] && print -r -- "TEST_ROLE=${conf[TEST_ROLE]}"
    [[ -n ${conf[RUN]:-} ]] && print -r -- "RUN=${conf[RUN]}"
    [[ ${conf[PROMPT]:-} != scheduled ]] && print -r -- "FROM=${conf[FROM]}"
    print -r -- "CHECK=${conf[CHECK]:-}"
    print -r -- "HOLD=${conf[HOLD]}"
    print -r -- "ALIGN=${conf[ALIGN]:-0}"
    print -r -- "TIMEOUT=${conf[TIMEOUT]}"
  } > "$tmp" || return 1
  mv -f -- "$tmp" "$dir/conf" || { rm -f -- "$tmp"; return 1; }
}

write_state() {
  local tmp="$dir/state.$$.$RANDOM"
  {
    print -r -- "ENABLED=${state[ENABLED]}"
    print -r -- "NEXT_DUE=${state[NEXT_DUE]}"
    print -r -- "LAST_SENT=${state[LAST_SENT]}"
    print -r -- "LAST_RESTART=${state[LAST_RESTART]}"
    print -r -- "LAST_TARGET=${state[LAST_TARGET]}"
    if [[ ${state[PAUSED]:-0} == 1 ]]; then print -r -- "PAUSED=1"; fi
    if [[ -n ${state[NOTICE_ID]:-} ]]; then print -r -- "NOTICE_ID=${state[NOTICE_ID]}"; fi
  } > "$tmp" || return 1
  mv -f -- "$tmp" "$dir/state" || { rm -f -- "$tmp"; return 1; }
}

# An aligned instance fires on the local clock's multiples of EVERY (every 60:
# on the hour), and skips a slot less than half an interval away.
schedule() {
  local period=$(( conf[EVERY] * 60 )) offset local_now
  if [[ ${conf[ALIGN]:-0} == 1 ]]; then
    offset=$(utc_offset)
    local_now=$(( NOW + offset ))
    state[NEXT_DUE]=$(( local_now - local_now % period + period - offset ))
    (( state[NEXT_DUE] - NOW < period / 2 )) && state[NEXT_DUE]=$(( state[NEXT_DUE] + period ))
  else
    state[NEXT_DUE]=$(( NOW - NOW % 60 + period ))
  fi
  write_state
}

utc_offset() {
  local zone=$(strftime %z $NOW)
  local seconds=$(( ${zone[2,3]} * 3600 + ${zone[4,5]} * 60 ))
  [[ ${zone[1]} == - ]] && seconds=$(( -seconds ))
  print -r -- $seconds
}

# Times shown are in the user's zone setting. It is read on first use, because most ticks show
# none; when it cannot be read, the machine's zone stands in.
shown_zone() {
  (( ${+SHOWN_ZONE} )) || typeset -g SHOWN_ZONE="$("$PY" "${SCRIPT:h:h}/lib/user_zone.py" 2>/dev/null)"
}
local_time() {
  shown_zone
  if [[ -n $SHOWN_ZONE ]]; then TZ=$SHOWN_ZONE strftime "$1" "$2"; else strftime "$1" "$2"; fi
}
next_line() { print -r -- "next_due=${state[NEXT_DUE]} ($(local_time '%Y-%m-%d %H:%M %Z' ${state[NEXT_DUE]}))" }
time_line() {
  if (( $2 == 0 )); then
    print -r -- "$1=0 (never)"
  else
    print -r -- "$1=$2 ($(local_time '%Y-%m-%d %H:%M:%S %Z' $2))"
  fi
}
fired_stamp() {
  print -r -- "$(local_time '%Y-%m-%d %H:%M:%S %Z' $NOW) / $(TZ=UTC strftime '%H:%M:%S' $NOW) UTC"
}
log_skip() { print -r -- "$fired | skip $1" >> "$dir/fire.log" }
log_error() { print -r -- "$fired | $1" >> "$STATE_DIR/notifier.log" }

cmd_new() {
  (( $# >= 2 )) || usage
  local name=$1 dir lock_fd target='' every='' command='' prompt='' run='' sender='' check='' hold=0 align=0 timeout=120
  local command_given=0 prompt_given=0 run_given=0 state_created=0 test_role=''
  shift
  valid_name "$name"
  while (( $# )); do
    case $1 in
      --to|--every|--command|--prompt|--run|--from|--check|--timeout|--test-role)
        (( $# >= 2 )) || usage
        case $1 in
          --to) target=$2 ;;
          --every) every=$2 ;;
          --command) command=$2; command_given=1 ;;
          --prompt) prompt=$2; prompt_given=1 ;;
          --run) run=$2; run_given=1 ;;
          --from) sender=$2 ;;
          --check) check=$2 ;;
          --timeout) timeout=$2 ;;
          --test-role) test_role=$2 ;;
        esac
        shift 2 ;;
      --hold) hold=1; shift ;;
      --aligned) align=1; shift ;;
      *) usage ;;
    esac
  done
  valid_minutes "$every"
  if (( run_given )); then
    [[ -n $run && -z $target && -z $sender && -z $check ]] || usage
    (( ! command_given && ! prompt_given && ! hold && ! align )) || usage
  else
    [[ -n $target ]] || usage
    (( command_given + prompt_given == 1 )) || usage
  fi
  (( command_given )) && [[ -z $command ]] && usage
  (( prompt_given )) && [[ $prompt != scheduled ]] && usage
  [[ -z $test_role || $prompt == scheduled ]] || usage
  [[ $timeout == <1-> ]] || die "timeout must be whole seconds above 0: $timeout"
  [[ -n $sender ]] || sender=$name
  dir=$(instance_dir "$name")
  mkdir -p -- "$dir" || die "cannot create $dir"
  [[ -e $dir/lock ]] || : > "$dir/lock"
  zsystem flock -f lock_fd "$dir/lock" || die "cannot lock $name"
  typeset -A conf state
  conf=(TARGET "$target" EVERY "$every" FROM "$sender" CHECK "$check" HOLD "$hold" ALIGN "$align" TIMEOUT "$timeout")
  (( command_given )) && conf[COMMAND]=$command
  (( prompt_given )) && conf[PROMPT]=$prompt
  [[ -n $test_role ]] && conf[TEST_ROLE]=$test_role
  (( run_given )) && conf[RUN]=$run
  if [[ ! -e $dir/state ]]; then
    state=(ENABLED 1 NEXT_DUE 0 LAST_SENT 0 LAST_RESTART 0 LAST_TARGET '')
    schedule || { zsystem flock -u "$lock_fd"; return 1; }
    state_created=1
  fi
  write_conf || { zsystem flock -u "$lock_fd"; return 1; }
  (( state_created )) && next_line
  zsystem flock -u "$lock_fd"
}

cmd_state() {
  local action=$1 name=$2 dir lock_fd
  valid_name "$name"
  [[ $action == interval ]] && valid_minutes "$3"
  require_instance "$name" || return 1
  dir=$(instance_dir "$name")
  zsystem flock -f lock_fd "$dir/lock" || die "cannot lock $name"
  typeset -A conf state
  read_conf
  read_state
  case $action in
    # A conversation pause stops a timer with `pause`, which marks it, and brings it back with
    # `unpause` only while the mark is there. Any explicit action clears the mark, so a timer
    # someone stopped or started during the pause stays as they left it.
    start) state[PAUSED]=0; state[ENABLED]=1; schedule; next_line ;;
    resume) state[PAUSED]=0; state[ENABLED]=1; write_state; next_line ;;
    stop) state[PAUSED]=0; state[ENABLED]=0; write_state ;;
    pause)
      if [[ ${state[ENABLED]:-0} == 1 ]]; then state[PAUSED]=1; state[ENABLED]=0; write_state; fi ;;
    unpause)
      if [[ ${state[PAUSED]:-0} == 1 ]]; then state[PAUSED]=0; state[ENABLED]=1; write_state; next_line; fi ;;
    restart) state[PAUSED]=0; state[LAST_RESTART]=$NOW; schedule; next_line ;;
    interval)
      conf[EVERY]=$3
      write_conf
      state[LAST_RESTART]=$NOW
      schedule
      next_line ;;
    align)
      conf[ALIGN]=$3
      write_conf
      state[LAST_RESTART]=$NOW
      schedule
      next_line ;;
  esac
  zsystem flock -u "$lock_fd"
}

# Claim before checking or sending. A concurrent tick or manual fire cannot
# claim the same scheduled slot twice.
instance_tick() {
  local name=$1 forced=$2 show_next=$3 dir lock_fd fired result rc socket prompt sender
  local target marker line scheduled_route='' notice_id='' previous_notice='' owner
  local check_pid watchdog_pid timeout_marker run_log stale
  local -a check_words run_words send_args
  typeset -A conf state
  dir=$(instance_dir "$name")
  [[ -r $dir/conf && -r $dir/state ]] || return 0
  zsystem flock -f lock_fd "$dir/lock" || { fired=$(fired_stamp); log_error "lock failed: $name"; return 1; }
  read_conf
  read_state
  if (( ! forced )) && { [[ ${state[ENABLED]:-0} != 1 ]] || (( NOW < ${state[NEXT_DUE]:-0} )); }; then
    zsystem flock -u "$lock_fd"
    return 0
  fi
  previous_notice=${state[NOTICE_ID]:-}
  schedule
  (( show_next )) && next_line
  zsystem flock -u "$lock_fd"
  fired=$(fired_stamp)

  if [[ -n ${conf[RUN]:-} ]]; then
    run_words=(${(Q)${(z)conf[RUN]}})
    timeout_marker="$dir/.run-timeout.$$.$RANDOM"
    # Two runs can overlap, so each run writes its own file. A stopped notifier leaves its file:
    # the next run removes each file whose process is gone.
    for stale in "$dir"/.run-log.*(N); do
      kill -0 "${${stale:t:r}:e}" 2>/dev/null || rm -f -- "$stale"
    done
    run_log="$dir/.run-log.$$.$RANDOM"
    "${run_words[@]}" > "$run_log" 2>&1 &
    check_pid=$!
    (
      zselect -t "$(( conf[TIMEOUT] * 100 ))" >/dev/null 2>&1
      if kill -0 "$check_pid" 2>/dev/null; then
        : > "$timeout_marker"
        kill -TERM "$check_pid" 2>/dev/null
      fi
    ) &
    watchdog_pid=$!
    wait "$check_pid"
    rc=$?
    kill -TERM "$watchdog_pid" 2>/dev/null
    wait "$watchdog_pid" 2>/dev/null
    result="exit $rc"
    if [[ -e $timeout_marker ]]; then
      rm -f -- "$timeout_marker"
      result=timeout
    fi
    # A line that the job marks stays in fire.log. run.log holds the output of the last run that ended.
    for line in ${(M)${(f)"$(<"$run_log")"}:#fire-log: *}; do
      print -r -- "$fired | ${line#fire-log: }" >> "$dir/fire.log"
    done
    mv -f -- "$run_log" "$dir/run.log" || rm -f -- "$run_log"
    print -r -- "$fired | run result $result" >> "$dir/fire.log"
    return 0
  fi

  if [[ -n ${conf[CHECK]:-} ]]; then
    check_words=(${(Q)${(z)conf[CHECK]}})
    timeout_marker="$dir/.check-timeout.$$.$RANDOM"
    "${check_words[@]}" &
    check_pid=$!
    (
      zselect -t "$(( conf[TIMEOUT] * 100 ))" >/dev/null 2>&1
      if kill -0 "$check_pid" 2>/dev/null; then
        : > "$timeout_marker"
        kill -TERM "$check_pid" 2>/dev/null
      fi
    ) &
    watchdog_pid=$!
    wait "$check_pid"
    rc=$?
    kill -TERM "$watchdog_pid" 2>/dev/null
    wait "$watchdog_pid" 2>/dev/null
    if [[ -e $timeout_marker ]]; then
      rm -f -- "$timeout_marker"
      log_skip 'check timeout'
      return 0
    fi
    if (( rc == 2 )); then
      rm -rf -- "$dir"
      log_error "removed $name (check exit 2)"
      return 0
    fi
    if (( rc != 0 )); then
      log_skip "check exit $rc"
      return 0
    fi
  fi

  if [[ ${conf[PROMPT]:-} == scheduled && -n ${conf[TEST_ROLE]:-} ]]; then
    scheduled_route=$("$PY" "$SEND" scheduled-target "${conf[TARGET]}")
    if (( $? != 0 )); then
      log_skip 'scheduled staff lookup failed'
      return 0
    fi
  fi
  if [[ -n $scheduled_route ]]; then
    target=${scheduled_route%% *}
    marker=$scheduled_route
  else
    socket=$(NOTIFIER_SESSIONS_DIR="$SESSIONS_DIR" "$PY" "$SESSIONS" member-socket "${conf[TARGET]}" 2>/dev/null)
    rc=$?
    if [[ -z $socket ]]; then
      # Exit 1 means there is no live session.
      if (( rc == 0 || rc == 1 )); then log_skip 'session not running'; else log_skip "session lookup exit $rc"; fi
      return 0
    fi
    target="uds:$socket"
    marker=$socket
  fi

  if (( ! forced )) && [[ -z $scheduled_route || -z $previous_notice ]] &&
      [[ ${conf[HOLD]:-0} == 1 ]] && (( ${state[LAST_SENT]:-0} > ${state[LAST_RESTART]:-0} )); then
    if [[ $marker != ${state[LAST_TARGET]:-} ]]; then
      if [[ -n $scheduled_route ]]; then
        print -r -- "$fired | hold released: owner changed" >> "$dir/fire.log"
      else
        print -r -- "$fired | hold released: socket changed" >> "$dir/fire.log"
      fi
    elif (( NOW - ${state[LAST_SENT]:-0} >= 2 * conf[EVERY] * 60 )); then
      print -r -- "$fired | hold released: two intervals" >> "$dir/fire.log"
    else
      log_skip hold
      return 0
    fi
  fi

  if [[ ${conf[PROMPT]:-} == scheduled ]]; then
    owner=${conf[TARGET]#session:}
    [[ -n $scheduled_route ]] && owner=${target#staff:}
    prompt=$("$PY" "${SCRIPT:h:h}/production/update_registration.py" delivery --owner "$owner" 2>&1)
    rc=$?
    if (( rc != 0 )); then
      print -u2 -r -- "notifier.sh: scheduled prompt failed for $name: ${(j: :)${(f)prompt}}"
      return 0
    fi
    if [[ $prompt != *$'\n'* || -z ${prompt#*$'\n'} ]]; then
      print -u2 -r -- "notifier.sh: scheduled prompt failed for $name: empty prompt or missing sender separator"
      return 0
    fi
    sender=${prompt%%$'\n'*}
    prompt=${prompt#*$'\n'}
  else
    sender=${conf[FROM]}
  fi

  zsystem flock -f lock_fd "$dir/lock" || { log_error "lock failed: $name"; return 1; }
  read_state
  state[LAST_SENT]=$NOW
  state[LAST_TARGET]=$marker
  if [[ -n $scheduled_route ]]; then
    notice_id=${state[NOTICE_ID]:-"notifier-$name-$EPOCHREALTIME-$$-$RANDOM"}
    state[NOTICE_ID]=$notice_id
  fi
  if ! write_state && [[ -n $notice_id ]]; then
    zsystem flock -u "$lock_fd"
    return 1
  fi
  zsystem flock -u "$lock_fd"

  send_args=(--to "$target" --from "$sender" --key "${notice_id:-notifier-$name}" --summary 'scheduled update' --timeout "${conf[TIMEOUT]}")
  [[ -n $notice_id ]] && send_args+=(--delivery-id "$notice_id")
  if [[ -n ${conf[COMMAND]:-} ]]; then
    send_args+=(--text "${conf[COMMAND]}")
  else
    send_args+=(--text "$prompt")
  fi
  if [[ -n ${NOTIFIER_SEND:-} ]]; then
    result=$("$NOTIFIER_SEND" "${send_args[@]}" 2>&1)
  else
    result=$("$PY" "${SCRIPT:h}/session_send.py" --routine "${send_args[@]}" 2>&1)
  fi
  rc=$?
  local finished=0 uncertain=0 line
  if [[ -n $notice_id ]]; then
    for line in "${(@f)result}"; do
      if (( rc == 0 )); then
        case $line in
          SENT:*|KEPT:*|'SKIPPED: the earlier copy has durable acceptance') finished=1 ;;
        esac
      elif (( rc == 1 )) && [[ $line == QUEUED:* ]]; then
        finished=1
      elif [[ $line == "PENDING: delivery '$notice_id' is uncertain"* ]]; then
        finished=1
        uncertain=1
      fi
    done
  fi
  if (( finished )); then
    zsystem flock -f lock_fd "$dir/lock" || { log_error "lock failed: $name"; return 1; }
    read_state
    if [[ ${state[NOTICE_ID]:-} == "$notice_id" ]]; then
      unset 'state[NOTICE_ID]'
      write_state || { zsystem flock -u "$lock_fd"; return 1; }
    elif (( uncertain )); then
      zsystem flock -u "$lock_fd"
      return 0
    fi
    zsystem flock -u "$lock_fd"
  fi
  print -r -- "$fired | exit $rc | to ${conf[TARGET]} $target | ${(j: :)${(f)result}}" >> "$dir/fire.log"
  return 0
}

last_tick_line() {
  local last=0
  [[ -r $STATE_DIR/.last_tick ]] && last=$(<"$STATE_DIR/.last_tick")
  if [[ $last == <1-> ]]; then
    print -r -- "last_tick=$last ($(( NOW - last )) s ago)"
  else
    print -r -- 'last_tick=0 (never)'
  fi
}

cmd_status() {
  local name=$1 dir
  typeset -A conf state
  valid_name "$name"
  require_instance "$name" || return 1
  dir=$(instance_dir "$name")
  read_conf
  read_state
  local mode=stopped
  [[ ${state[ENABLED]:-0} == 1 ]] && mode=enabled
  local aligned=''
  [[ ${conf[ALIGN]:-0} == 1 ]] && aligned=' on the clock'
  if [[ -n ${conf[RUN]:-} ]]; then
    print -r -- "$name runs ${conf[RUN]} every ${conf[EVERY]} min, $mode"
  else
    print -r -- "$name → ${conf[TARGET]} every ${conf[EVERY]} min$aligned, $mode"
  fi
  next_line
  time_line last_sent "${state[LAST_SENT]}"
  time_line last_restart "${state[LAST_RESTART]}"
  last_tick_line
  [[ -r $dir/fire.log ]] && tail -n 5 -- "$dir/fire.log"
  return 0
}

cmd_status_all() {
  local dir name mode
  typeset -A conf state
  shown_zone
  for dir in "$STATE_DIR"/*(/N); do
    [[ -r $dir/conf && -r $dir/state ]] || continue
    name=${dir:t}
    read_conf
    read_state
    mode=stopped
    [[ ${state[ENABLED]:-0} == 1 ]] && mode=enabled
    print -r -- "$name every ${conf[EVERY]} min next $(local_time '%H:%M' ${state[NEXT_DUE]}) $mode"
  done
  last_tick_line
}

cmd_health() {
  local name=$1 dir last=0 line previous='' latest=''
  local result_pattern='\| exit ([0-9]+) \|'
  typeset -A conf state
  valid_name "$name"
  if ! require_instance "$name" 2>/dev/null; then
    print -r -- 'failing: no instance'
    return 1
  fi
  dir=$(instance_dir "$name")
  read_state
  [[ -r $STATE_DIR/.last_tick ]] && last=$(<"$STATE_DIR/.last_tick")
  if [[ $last != <1-> ]] || (( NOW - last > 120 )); then
    if [[ $last == <1-> ]]; then
      print -r -- "failing: no tick since $(local_time '%Y-%m-%d %H:%M:%S %Z' $last)"
    else
      print -r -- 'failing: no tick since never'
    fi
    return 1
  fi
  if [[ ${state[ENABLED]:-0} != 1 ]]; then
    print -r -- 'ok: stopped'
    return 0
  fi
  read_conf
  if [[ -n ${conf[RUN]:-} ]]; then
    # Older run logs omitted successes.
    result_pattern='^[^|]+ \| run result (exit [0-9]+|timeout)$'
  fi
  if [[ -r $dir/fire.log ]]; then
    while IFS= read -r line; do
      if [[ $line =~ $result_pattern ]]; then
        previous=$latest
        latest=$match[1]
      fi
    done < "$dir/fire.log"
  fi
  if [[ -n ${conf[RUN]:-} ]]; then
    if [[ -n $latest && $latest != 'exit 0' ]]; then
      print -r -- "failing: last run $latest"
      return 1
    fi
  elif [[ -n $previous && $previous != 0 && $latest != 0 ]]; then
    print -r -- "failing: last two sends exit $previous, $latest"
    return 1
  fi
  print -r -- ok
}

run_due() {
  local name=$1 fired
  instance_tick "$name" 0 0 || { fired=$(fired_stamp); log_error "tick failed: $name"; }
}

# A background child stays in the tick service's cgroup (or launchd job).
# Start a separate service so the run, watchdog and final log write stay alive.
launch_run() {
  local name=$1 label="session-notifier-$1-$$-$RANDOM"
  local -a command
  command=(/usr/bin/env "HOME=$HOME" "PATH=$PATH" "NOTIFIER_STATE_DIR=$STATE_DIR"
    "NOTIFIER_SESSIONS_DIR=$SESSIONS_DIR" "NOTIFIER_NOW_EPOCH=$NOW" "$SCRIPT" run-due "$name")
  launch_job "$label" "${command[@]}"
}

# One detached service launcher for scheduled runs and the repeat-notice drain.
launch_job() {
  local label=$1
  shift
  local -a command
  command=("$@")
  case ${NOTIFIER_PLATFORM:-$OSTYPE} in
    linux*) systemd-run --user --collect --quiet --no-block --unit "$label" -- "${command[@]}" >/dev/null 2>&1 ;;
    darwin*)
      command=(/bin/sh -c '"$@"; launchctl remove "$0"' "$label" "${command[@]}")
      launchctl submit -l "$label" -- "${command[@]}" >/dev/null 2>&1 || return 1
      # macOS only registers a submitted job; kickstart starts it.
      launchctl kickstart "gui/$UID/$label" >/dev/null 2>&1 && return 0
      launchctl remove "$label" >/dev/null 2>&1
      return 1 ;;
    *) return 1 ;;
  esac
}

# Cancel each emergency push whose cause is fixed. send.py prints one line per record; only a failure is logged.
clear_check() {
  local output fired
  if [[ -n ${NOTIFIER_SEND:-} ]]; then
    output=$("$NOTIFIER_SEND" clear-check 2>&1)
  else
    output=$("$PY" "$SEND" clear-check 2>&1)
  fi
  (( $? == 0 )) && return 0
  fired=$(fired_stamp)
  log_error "clear-check: ${output//$'\n'/ / }"
}

question_push_job() {
  local job=$1 output fired
  if [[ -n ${NOTIFIER_SEND:-} ]]; then
    output=$("$NOTIFIER_SEND" "$job" 2>&1)
  else
    output=$("$PY" "$SEND" "$job" 2>&1)
  fi
  if (( $? != 0 )) && [[ -n $output ]]; then
    fired=$(fired_stamp)
    log_error "$job: ${output//$'\n'/ / }"
  fi
}

ensure_production_backup() {
  [[ -z ${NOTIFIER_STATE_DIR:-} && $(hostname -s) == natedev ]] || return 0
  local name=production-backup command backup_script="${SCRIPT:h:h}/production/log_backup.py"
  [[ ! -r $STATE_DIR/$name/conf || ! -r $STATE_DIR/$name/state ]] || return 0
  # The first successful hourly run ends the legacy LOG backup route.
  command="${(q)PY} ${(q)backup_script} --hourly"
  cmd_new "$name" --every 60 --run "$command" >/dev/null
}

ensure_refused_actions() {
  [[ -z ${NOTIFIER_STATE_DIR:-} || ${NOTIFIER_REFUSED_ACTIONS:-} == 1 ]] || return 0
  [[ $(hostname -s) == natedev ]] || return 0
  local name=refused-actions
  [[ ! -r $STATE_DIR/$name/conf || ! -r $STATE_DIR/$name/state ]] || return 0
  cmd_new "$name" --every 1 --run "${(q)PY} -m scripts.production.refused_actions scan" >/dev/null
}

courier_check_due() {
  local state=${XDG_STATE_HOME:-$HOME/.local/state}
  local record=$state/message/courier-unread.told
  local -a told=() pending missing
  if [[ -s $record ]]; then
    told=( "${(@f)$(<"$record")}" )
    pending=( "$state/cargo-courier/mailboxes"/*/pending/*.json(N.:t:r) )
    missing=( ${told:|pending} )
    (( ${#missing} )) && return 0
  fi

  # Use the same 15 minutes as courier_unread.py. Read only files with new IDs.
  local mail content
  for mail in "$state/cargo-courier/mailboxes"/staff-*/pending/*.json(N.mm+14); do
    (( ${told[(Ie)$mail:t:r]} )) && continue
    content=$(<"$mail") || continue
    if [[ $content =~ '"reason"[[:space:]]*:[[:space:]]*"service_notice"' &&
          $content =~ '"priority"[[:space:]]*:[[:space:]]*"urgent"' ]]; then
      return 0
    fi
  done
  return 1
}

cmd_tick() {
  local tick_fd dir name fired
  local -a deferred_runs
  typeset -A state conf
  [[ -d $STATE_DIR ]] || mkdir -p -- "$STATE_DIR" || return 0
  [[ -e $STATE_DIR/.tick.lock ]] || : > "$STATE_DIR/.tick.lock"
  zsystem flock -t 0 -f tick_fd "$STATE_DIR/.tick.lock" || return 0
  print -r -- "$NOW" > "$STATE_DIR/.last_tick"
  ensure_refused_actions || { fired=$(fired_stamp); log_error "cannot register the refusal scan"; }
  ensure_production_backup || log_error "cannot register the production backup job"
  for dir in "$STATE_DIR"/*(/N); do
    [[ -r $dir/conf && -r $dir/state ]] || continue
    read_state
    [[ ${state[ENABLED]:-0} == 1 && ${state[NEXT_DUE]:-0} == <0-> ]] || continue
    (( NOW >= state[NEXT_DUE] )) || continue
    name=${dir:t}
    [[ $name != refused-actions || $(hostname -s) == natedev ]] || continue
    read_conf
    if [[ -n ${conf[RUN]:-} ]]; then
      if ! launch_run "$name"; then
        fired=$(fired_stamp)
        log_error "run launcher unavailable: $name; waiting after tick"
        deferred_runs+=("$name")
      fi
    else
      ( run_due "$name" ) &
    fi
  done
  wait
  zsystem flock -u "$tick_fd"
  for name in "${deferred_runs[@]}"; do
    run_due "$name"
  done
  if [[ -z ${NOTIFIER_STATE_DIR:-} ]]; then
    local console_host
    if console_host=$(source "${SCRIPT:h:h}/lib/conf.sh" && conf_value console for_you.host) &&
       [[ -n $console_host && $(hostname -s) == "$console_host" ]]; then
      launch_job "console-watch" "$PY" "${SCRIPT:h:h}/review_links/console_watch.py"
    fi
    local -a queues=("${XDG_STATE_HOME:-$HOME/.local/state}/message/queue"/*.jsonl(N))
    if (( ${#queues} )) && grep -Fq -e '"result_context"' -e 'Detached run result.' -e 'kept-handoff:kept' -- "${queues[@]}" >/dev/null; then
      launch_job "message-reply-timers" "$PY" "$SEND" check-reply-timers --results-only || log_error "message timer check failed"
    fi
    if courier_check_due; then
      launch_job "courier-unread" "$PY" "${SEND:h}/courier_unread.py" || log_error "courier alert check failed"
    fi
    launch_job "unit-run-end-recovery" "$PY" "${SCRIPT:h:h}/direct/progress_history.py" recover-run-ends
  fi
  local job_staff_file=${STAFF_FILE:-$HOME/.local/state/staff/staff.json}
  local -a document_jobs=("${job_staff_file:h}/document-jobs/pending"/*(N))
  if (( ${#document_jobs} )); then
    local -a job_env=()
    if [[ -n ${STAFF_FILE:-} ]]; then
      job_env=(/usr/bin/env "STAFF_FILE=$STAFF_FILE")
    fi
    launch_job "document-job-notices" "${job_env[@]}" "$PY" "${SCRIPT:h:h}/herdr/turn_end.py" retry-document-notices
  fi
  # After the unlock, so a slow check never holds the scheduled messages back.
  local repeat_state=${NOTIFIER_REPEAT_STATE:-}
  if [[ -z $repeat_state && -z ${NOTIFIER_STATE_DIR:-} ]]; then
    repeat_state=${XDG_STATE_HOME:-$HOME/.local/state}/message/repeats
  fi
  if [[ -n $repeat_state && -d $repeat_state ]]; then
    local -a drain_command
    drain_command=(/usr/bin/env "HOME=$HOME" "PATH=$PATH"
      "XDG_STATE_HOME=${XDG_STATE_HOME:-$HOME/.local/state}"
      "SEND_REPEAT_STATE=$repeat_state")
    [[ -z ${CONF_DIR:-} ]] || drain_command+=("CONF_DIR=$CONF_DIR")
    drain_command+=("$PY" "${SEND:h}/repeat_guard.py" notices)
    if [[ -n ${NOTIFIER_SEND:-} ]]; then
      drain_command+=("$NOTIFIER_SEND" repeat-notices)
    else
      drain_command+=("$PY" "$SEND" repeat-notices)
    fi
    launch_job "send-repeat-notices-$$-$RANDOM" "${drain_command[@]}" || log_error "repeat drain launcher unavailable"

  fi
  local notify_state=${NOTIFY_STATE_DIR:-$HOME/.local/state/notify}
  if [[ -z ${NOTIFIER_STATE_DIR:-} || -n ${NOTIFY_STATE_DIR:-} ]]; then
    local question_pushes=$notify_state/question-pushes
    local -a bindings=("$question_pushes"/*.json(N))
    if (( ${#bindings} )) || [[ -s $notify_state/silence-kept.jsonl ]]; then
      question_push_job question-push-drain
    fi
    if [[ -s $notify_state/silence-kept.jsonl && ! -e $notify_state/silence.json ]]; then
      question_push_job question-push-release
    fi
  fi
  [[ -n $EMERGENCIES && -s $EMERGENCIES ]] && clear_check
  return 0
}

(( $# >= 1 )) || usage
action=$1
shift
case $action in
  new) cmd_new "$@" ;;
  start|resume|stop|restart|pause|unpause)
    (( $# == 1 )) || usage
    cmd_state "$action" "$1" ;;
  interval)
    (( $# == 2 )) || usage
    cmd_state interval "$1" "$2" ;;
  align)
    (( $# == 2 )) || usage
    case $2 in
      on) cmd_state align "$1" 1 ;;
      off) cmd_state align "$1" 0 ;;
      *) usage ;;
    esac ;;
  fire)
    (( $# == 1 )) || usage
    valid_name "$1"
    require_instance "$1" || exit 1
    instance_tick "$1" 1 1 ;;
  remove)
    (( $# == 1 )) || usage
    valid_name "$1"
    rm -rf -- "$(instance_dir "$1")" ;;
  status)
    (( $# <= 1 )) || usage
    if (( $# )); then cmd_status "$1"; else cmd_status_all; fi ;;
  health)
    (( $# == 1 )) || usage
    cmd_health "$1" ;;
  tick)
    (( $# == 0 )) || usage
    cmd_tick ;;
  run-due)
    (( $# == 1 )) || usage
    valid_name "$1"
    run_due "$1" ;;
  run-due-and-remove)
    (( $# == 2 )) || usage
    valid_name "$1"
    valid_name "$2"
    run_due "$1"
    if ! launchctl remove "$2"; then
      fired=$(fired_stamp)
      log_error "launchctl remove failed: $2"
    fi ;;
  *) usage ;;
esac
