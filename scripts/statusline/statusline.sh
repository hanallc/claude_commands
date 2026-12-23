# shellcheck shell=sh
# Source this file from the statusLine command with statusline set to this folder.
# Read the account, colors, zone, quota labels and branch with shell builtins.
# jq reads the staff row of the session, so the assignment is current at each draw. The shell reads the review count.
# One shared file holds the Codex account labels (List 5965). assignment.py makes it again, at most once in each
# period, and only while a session draws its line. It also starts the comparison refresh.

: "${statusline:?}"

if [ -n "${CONF_READ_LOG:-}" ]; then
  # shellcheck source=/dev/null
  . "$statusline/../lib/conf_record.sh"
fi

config="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
account=
{ read -r account < "$config/account-label"; } 2>/dev/null
# The cache in the config home is valid only while its legacy login remains.
home_config=/dev/null
if [ "$config" = "$HOME/.claude" ] && [ -f "$HOME/.claude.json" ] && [ -r "$HOME/.claude.json" ]; then
  home_config="$HOME/.claude.json"
fi
legacy_home=
[ "$config" != "$HOME/.claude" ] || legacy_home=1

staff="${STAFF_FILE:-$HOME/.local/state/staff/staff.json}"
[ -f "$staff" ] && [ -r "$staff" ] || staff=/dev/null

labels="$HOME/.local/state/agent-notes/by-label.json"
[ -r "$labels" ] || labels=/dev/null

config_dir="${CONF_DIR:-$statusline/../../config}"
colors="$config_dir/statusline.conf"
[ -r "$colors" ] || colors=/dev/null
[ -z "${CONF_READ_LOG:-}" ] || [ "$colors" = /dev/null ] || conf_record statusline

zone=${USER_ZONE:-}
if [ -z "$zone" ]; then
  zone_conf="$config_dir/user_zone.conf"
  zone_stem=${zone_conf##*/}
  [ -z "${CONF_READ_LOG:-}" ] || conf_record "${zone_stem%.conf}"
  {
    while IFS= read -r line; do
      case $line in zone=*) zone=${line#zone=}; break ;; esac
    done < "$zone_conf"
  } 2>/dev/null
fi
export TZ="${zone:-America/New_York}"
# NixOS's glibc finds zone files only through TZDIR; a bare environment would get UTC.
[ -n "${TZDIR:-}" ] || [ ! -d /etc/zoneinfo ] || export TZDIR=/etc/zoneinfo

# A session with its own settings has its own shared file.
shared_folder="${SHOWRUNNER_STATE_DIR:-$HOME/.local/state/showrunner}/counts/statusline${CONF_DIR:+/$CONF_DIR}"
shared="$shared_folder/rows.json"
# After /clear, the first draw of a staff member waits this many seconds for the SessionStart hook to move its staff row.
staff_wait_seconds=5
# A Herdr pane keeps the id of the last session that drew in it. Only a session with a new id can wait, one time.
pane_file=
previous=
if [ "${HERDR_ENV:-}" = 1 ] && [ -n "${HERDR_PANE_ID:-}" ] && [ -z "${STATUSLINE_CODEX_HOME:-}" ]; then
  pane_name="${HERDR_SESSION:-default}-$HERDR_PANE_ID"
  case $pane_name in
    *[!A-Za-z0-9_:-]*) ;;
    *)
      pane_file="$shared_folder/panes/$pane_name"
      { read -r previous < "$pane_file"; } 2>/dev/null
      ;;
  esac
fi

set -- -r --arg pwd "$PWD" --arg account "$account" --arg legacy_home "$legacy_home" --rawfile home_config "$home_config" \
  --slurpfile labels "$labels" --rawfile staff "$staff" --arg previous "$previous" \
  --rawfile colors "$colors" -f "$statusline/statusline.jq"

newline='
'

# Give the state and the session id on the first two lines. After "wait", the payload follows. Else the name of the review count file,
# the color of the review count, the folder of the branch and the rows follow. The argument "last" ends each wait.
draw() {
  rows=$shared
  [ -r "$rows" ] || rows=/dev/null
  jq --rawfile shared "$rows" "$@"
}

make_shared_rows() {
  CONF_DIR="$config_dir" STATUSLINE_SHARED_ROWS="$shared" \
    "$statusline/../lib/py" --isolated "$statusline/assignment.py" </dev/null >/dev/null
}

# Print the branch of the checkout that holds the folder, with the rules of git_files.locate and git_files.head.
branch_of() {
  cd -P -- "$1" 2>/dev/null || return 0
  checkout=$PWD
  until [ -e "$checkout/.git" ] || [ -L "$checkout/.git" ]; do
    [ -n "$checkout" ] || return 0
    checkout=${checkout%/*}
  done
  git_folder=$checkout/.git
  if [ -f "$git_folder" ]; then
    line=
    { IFS= read -r line < "$git_folder"; } 2>/dev/null
    case $line in gitdir:*) line=${line#gitdir:} ;; *) return 0 ;; esac
    line=${line#"${line%%[! ]*}"}
    case $line in '') return 0 ;; /*) git_folder=$line ;; *) git_folder=$checkout/$line ;; esac
  fi
  [ -f "$git_folder/HEAD" ] || return 0
  head=
  { IFS= read -r head < "$git_folder/HEAD"; } 2>/dev/null
  case $head in
    '') ;;
    'ref: refs/heads/'*) printf '%s' "${head#ref: refs/heads/}" ;;
    *) printf 'detached %.7s' "$head" ;;
  esac
}

# Print the open review count of the session. The writer keeps a whole number in the file.
review_row() {
  [ -n "$1" ] || return 0
  count=
  { read -r count < "$HOME/.local/state/adhoc_review/$1"; } 2>/dev/null
  case $count in ''|*[!0-9]*) return 0 ;; esac
  [ "$count" -gt 0 ] || return 0
  word=items
  [ "$count" -ne 1 ] || word=item
  printf 'Review: %s\033[1m%s\033[22m adhoc %s' "$2" "$count" "$word"
  [ -z "$2" ] || printf '\033[0m'
  printf '\n'
}

# Move the first line of the drawn text to "line".
next_line() {
  line=${drawn%%"$newline"*}
  drawn=${drawn#*"$newline"}
}

# Move the state and the session id of the drawn text to "state" and "session".
next_state() {
  next_line
  state=$line
  next_line
  session=$line
}

drawn=$(draw --arg last "" "$@") || exit 1
next_state
seconds_left=0
if [ -n "$pane_file" ] && [ -n "$session" ] && [ "$session" != "$previous" ]; then
  # Write the id before the wait, so that a draw that Claude Code stops does not wait again.
  [ -d "$shared_folder/panes" ] || mkdir -p "$shared_folder/panes" 2>/dev/null
  # With no saved id, the next draw waits again. So this draw does not wait.
  if { printf '%s\n' "$session" > "$pane_file"; } 2>/dev/null; then seconds_left=$staff_wait_seconds; fi
fi
while [ "$state" = "wait staff" ]; do
  last=1
  if [ "$seconds_left" -gt 0 ]; then
    sleep 1
    seconds_left=$((seconds_left - 1))
    [ "$seconds_left" -eq 0 ] || last=
  fi
  drawn=$(printf '%s' "$drawn" | draw --arg last "$last" "$@") || exit 1
  next_state
done
if [ "$state" = "wait rows" ]; then
  make_shared_rows
  drawn=$(printf '%s' "$drawn" | draw --arg last 1 "$@") || exit 1
  next_state
  # The Codex footer keeps its last good footer when this draw fails.
  [ "$state" != none ] || exit 1
fi
case $state in
  "start "*)
    # The first session that creates the claim starts one read. A read that succeeds removes the claims before it.
    [ -d "$shared_folder" ] || mkdir -p "$shared_folder" 2>/dev/null
    if (set -C && : > "$shared_folder/claim-${state#start }") 2>/dev/null; then
      # The refresh closes the output of this draw. A reader waits until each process that holds it ends.
      { exec >/dev/null 2>&1; make_shared_rows; } &
    fi
    ;;
esac
next_line
count_file=$line
next_line
count_color=$line
next_line
branch=
[ -z "$line" ] || branch=$(branch_of "$line")
if [ -n "$branch" ]; then
  first=${drawn%%"$newline"*}
  printf '%s | %s%s\n' "$first" "$branch" "${drawn#"$first"}"
else
  printf '%s\n' "$drawn"
fi
review_row "$count_file" "$count_color"
