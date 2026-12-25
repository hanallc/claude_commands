# Render the assignment, path, account, model and usage.
# statusline.sh supplies the staff file and the shared rows. A direct caller supplies the fields as arguments.

# A draw starts one new read of the shared rows after this many seconds (List 5965).
def shared_rows_seconds: 5;
# A Codex footer shows its account label while that read runs. For an older label it waits for the read.
def shared_rows_limit: 3 * shared_rows_seconds;
# One draw in this many seconds can start a read, also after a read that failed. It is the time limit of a read.
def shared_read_seconds: 30;

def trim: gsub("^\\s+|\\s+$"; "");

# Parse once per render. Values remain text until their field validates them.
def color_config:
  reduce (split("\n")[] | sub("(^|\\s)#.*$"; "") | trim
          | select(. != "") | index("=") as $equals
          | select($equals != null)
          | {key: (.[:$equals] | trim), value: (.[$equals + 1:] | trim)}) as $entry
    ({}; .[$entry.key] = $entry.value);

# Convert the six validated hex digits to three decimal channels.
def rgb_code:
  ascii_downcase | .[1:] | explode
  | map(if . >= 97 then . - 87 else . - 48 end)
  | "38;2;\(.[0] * 16 + .[1]);\(.[2] * 16 + .[3]);\(.[4] * 16 + .[5])";

def color($config; $key):
  . as $text
  | ($config[$key] // "") as $value
  | (if ($value | test("^#[0-9a-fA-F]{6}$")) then ($value | rgb_code)
     else {black: 30, red: 31, green: 32, yellow: 33, blue: 34, magenta: 35,
      cyan: 36, white: 37, "bright-black": 90, "bright-red": 91,
      "bright-green": 92, "bright-yellow": 93, "bright-blue": 94,
      "bright-magenta": 95, "bright-cyan": 96, "bright-white": 97,
      orange: "38;5;208", purple: "38;5;141", pink: "38;5;211",
      teal: "38;5;30", brown: "38;5;137", mauve: "38;5;139"}
     [$value] end) as $code
  | if $code == null then $text else "\u001b[\($code)m\($text)\u001b[0m" end;

def level_color($config; $family; $value):
  (try ($config[$family + ".warn"] | tonumber
        | if isfinite and (isnan | not) then . else null end) catch null) as $warn
  | (try ($config[$family + ".alarm"] | tonumber
          | if isfinite and (isnan | not) then . else null end) catch null) as $alarm
  | if ($warn | type) != "number" or ($alarm | type) != "number" then .
    else color($config; "level." +
      (if (if $family == "tokens" then $value >= $alarm else $value <= $alarm end) then "alarm"
       elif (if $family == "tokens" then $value >= $warn else $value <= $warn end) then "warn"
       else "ok" end))
    end;

# Thousands separators, matching `printf "%'d"` under en_US: walk the digits
# from the right and insert a comma (codepoint 44) before every third one. The
# comma goes BEFORE the digit because the list is still reversed here -- the
# final reverse puts it after.
def commas: tostring | explode | reverse | to_entries
  | map(if .key > 0 and .key % 3 == 0 then [44, .value] else [.value] end)
  | flatten | reverse | implode;

def remaining($window):
  ($window.used_percentage? // null) as $used
  | if ($used | type) == "number" then
      ((100 - $used) | floor
       | if . < 0 then 0 elif . > 100 then 100 else . end)
    else empty
    end;

# Seconds east of UTC that the user's clock shows at this epoch second, and that
# offset as strftime's %z writes it.
def offset: (localtime | mktime) - .;
def as_z: (if . < 0 then "-" else "+" end) + ((fabs / 3600 | floor) + 100 | tostring | .[1:])
  + ((fabs % 3600 / 60 | floor) + 100 | tostring | .[1:]);

# Epoch seconds as wall-clock time in the user's zone, formatted by strftime
# $fmt and followed by the zone's abbreviation. statusline.sh sets TZ to the
# zone in config/user_zone.conf, so strflocaltime does not use the machine's
# zone (natedev's is EDT, the Mac's Pacific). In the hour a clock repeats when
# daylight saving ends, jq can label a time with the other pass's name (01:30
# EDT for 01:30 EST): its label comes from glibc's mktime, whose guess depends on
# earlier calls. So the name comes from this second or one two hours either
# side, the first whose own %z, read in the same call, is the offset it shows.
def user_time($fmt):
  . as $t
  | ($t | offset) as $off
  | [$t, $t + 7200, $t - 7200]
  | map(select(offset == $off) | strflocaltime("%z %Z") | split(" ")
        | select(.[0] == ($off | as_z)) | .[1])
  | ($t | strflocaltime($fmt)) + " " + (first // ($t | strflocaltime("%Z")));

# The stored window of this name for this session's account label, or null.
def label_window($account; $name):
  ($ARGS.named.labels // [])[0] // {} | .[($account | gsub(" "; ""))] // {} | .[$name] // null;

# The window as agent_notes last read it for this session's account label
# (~/.local/state/agent-notes/by-label.json), which is the number the quota
# alerts use. The response's own figure is a different counter and lags it.
# That reading stands only while it is under 10 minutes old and its window has
# not reset; otherwise the response's figure does, so the line never goes blank.
def window($account; $name; $live):
  label_window($account; $name) as $stored
  | if ($stored | type) == "object"
       and ($stored.at | type) == "number" and (now - $stored.at) <= 600
       and (($stored.resets_at | type) != "number" or $stored.resets_at > now)
       and ($stored.left | type) == "number"
    then {used_percentage: (100 - $stored.left), resets_at: $stored.resets_at}
    else $live
    end;

# " <N.N>%" for a Fable session, from the last reading of the Fable weekly window of its account (List 1250).
# The response has no Fable figure. So the reading stands until its window resets, as on the Accounts page.
def fable_left($config; $account):
  select(any(.model.display_name?, .model.id?; strings | test("fable"; "i")))
  | label_window($account; "weekly_fable")
  | objects
  | select((.left | type) == "number" and .left >= 0 and .left <= 100
           and ((.resets_at | type) != "number" or .resets_at > now))
  | .left as $left
  | ($left * 10 | round) as $tenths
  | " " + ("\($tenths / 10 | floor).\($tenths % 10)%" | level_color($config; "left"; $left));

# "<label> <N>% left", then " until <reset time>" when the window carries one.
def usage($config; $label; $window; $fmt):
  remaining($window) as $left
  | ($window.resets_at? // null) as $reset
  | $label + " " + ("\($left)% left" | level_color($config; "left"; $left))
    + (if ($reset | type) == "number" then " until " + ($reset | user_time($fmt)) else "" end);

# Give the staff rows of this machine. A missing or damaged file has no rows.
def staff_rows:
  [try ($ARGS.named.staff | fromjson | .rows[]) catch empty
   | objects | select(.kind != "producer" and .kind != "test_producer" or (has("retired_producer") | not))];

# Give the assignment text, its color role and the name of the review count file of one session.
# A staff member that starts again with /clear keeps its row under the old session id until the SessionStart hook ends.
# "moves" tells that the row of the session before this one in the pane can still change to this session.
def session_fields($id):
  staff_rows as $rows
  | first(($rows[] | select(.current_session == $id)), null) as $row
  | if $row == null then
      ($ARGS.named.previous // "") as $previous
      | {assignment: "unassigned", role: "unassigned", count_file: $id,
         moves: ($previous != "" and $id != "" and any($rows[]; .current_session == $previous))}
    else
      ($row.name + " " + $row.kind) as $named
      | first(($rows[] | select(.id == $row.parent) | " for " + .name), "") as $parent
      | (if $row.kind | startswith("test_") then [$named, $row.kind]
         elif $row.kind == "showrunner" then [$named, "showrunner"]
         elif $row.kind == "worker" then ["worker", "worker"]
         elif $row.kind == "producer" then [$row.name + " the producer", "producer"]
         else [$row.name + " unit" + $parent, "unit-director"] end) as [$assignment, $role]
      | {$assignment, $role, count_file: $row.id}
    end;

# Give the fields of this session, with the state that statusline.sh acts on.
def shared_fields:
  .session_id as $id
  | ($ENV.STATUSLINE_CODEX_HOME // "") as $codex_home
  | ($ARGS.named.shared | try fromjson catch null) as $shared
  | (if ($shared | type) == "object" and ($shared.at | type) == "number" and ($shared.codex_accounts | type) == "object"
     then now - $shared.at else -1 end) as $age
  | ($age >= 0 and $age <= shared_rows_seconds) as $new
  | session_fields($id | strings // "") as $fields
  | "start \(now / shared_read_seconds | floor)" as $start
  | (if $codex_home == "" then
       # A Claude line needs the read only for the comparison refresh.
       if $fields.moves and $ARGS.named.last == "" then "wait staff"
       elif $new or ($age >= 0 and now < ($shared.comparison_due | numbers // 0)) then "use"
       else $start end
     elif $ARGS.named.last == "" and ($age < 0 or $age > shared_rows_limit or ($shared.codex_accounts | has($codex_home) | not))
     then "wait rows"
     elif $age < 0 or $age > shared_rows_limit then "none"
     elif $new then "use"
     else $start end) as $state
  | {$state,
     fields: ($fields + {codex_account: ($shared.codex_accounts[$codex_home]? // "")})};

(if type == "object" then . else error("Expected one status payload") end)
| ($ARGS.named | has("shared")) as $from_shell
| (if $from_shell then shared_fields else {state: "use", fields: $ARGS.named} end) as {$state, fields: $render}
| (.session_id? | strings // "" | if test("\\A[A-Za-z0-9_-]+\\z") then . else "" end) as $session
| if $state | startswith("wait ") then "\($state)\n\($session)\n" + tojson else
($ARGS.named.colors // "" | color_config) as $colors
| (if ($ENV.STATUSLINE_CODEX_HOME // "") != "" then
     # The label of the Claude config home never names a Codex account.
     ($render.codex_account | strings // "")
   elif ($ARGS.named.legacy_home // "") == "1" then
     ($ARGS.named.home_config // "" | try (fromjson | .oauthAccount.emailAddress // "") catch "") as $login
     | if ($login | type) == "string" and $login != "" then ($ARGS.named.account // "") else "" end
   else ($ARGS.named.account // "") end) as $account
| ((.workspace.current_dir // .cwd // "") | if . == "" then $pwd else . end) as $d
# Trailing slashes stripped first, so "/etc/nixos/" gives "/etc/nixos"; "/" stays "/".
| ($d | sub("(?<=.)/+$"; "")) as $full
| ($ENV.HOME // "" | sub("/+$"; "")) as $home
| (if $home == "" then $full
   elif $full == $home then "~"
   elif ($full | startswith($home + "/")) then "~" + $full[($home | length):]
   else $full end) as $path
| ((.model.display_name // "")
   + (if (.effort.level // "") == "" then "" else " " + .effort.level end)) as $m
| ([
     ($render.assignment // "" | select(. != "") | color($colors; "role." + $render.role)),
     $path,
     ($render.branch // "" | select(. != ""))
   ] | join(" | ")) as $first_line
| ([
     # A label is a note name; an address never reaches the line.
     (if $account == "" or ($account | contains("@")) then empty
      elif ($account | test("^claude [0-9]+$")) then $account | sub(" "; "")
      else $account end | . as $label | color($colors; "account." + $label)),
     (. as $payload | $m | select(. != "") | . + (first($payload | fable_left($colors; $account)) // "")),
     # Tokens show once the response carries a count.
     (.context_window as $context
      | select(($context.total_input_tokens? | type) == "number")
      | ($context.total_input_tokens | commas)
      | if ($context.context_window_size | type) == "number" and $context.context_window_size > 0
           and ($context.total_input_tokens | type) == "number"
        then level_color($colors; "tokens"; $context.total_input_tokens * 100 / $context.context_window_size)
        else . end),
     # The 5-hour window shows only when under 10% of it is left (user, 2026-10-18).
     (window($account; "five_hour"; .rate_limits.five_hour?) as $five_hour
      | select((remaining($five_hour) // 100) < 10)
      | usage($colors; "5-hour"; $five_hour; "%H:%M")),
     usage($colors; "weekly"; window($account; "weekly"; .rate_limits.seven_day?); "%a %H:%M")
   ] | join(" | ")) as $second_line
| [$first_line, $second_line] | map(select(. != "")) | join("\n")
| if $from_shell then
    # The shell adds the branch of a unit's folder to the end of the first row, and the review count as the last row.
    "\($state)\n\($session)\n"
    + ($render.count_file | if test("\\A[A-Za-z0-9_-]+\\z") then . else "" end) + "\n"
    + (" " | color($colors; "counts.adhoc_items") | .[:index(" ")]) + "\n"
    + (if ($render.role | . == "unit-director" or . == "test_unit") and ($d | contains("\n") | not) then $d else "" end)
    + "\n" + .
  else . end
end
