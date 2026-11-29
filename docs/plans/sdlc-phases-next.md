# sdlc-phases — Next

## Items to consider

- [x] **Every read-only Claude review runs without file-edit tools**
  - Done in Phase 31 (855fe2c15, 2026-11-15).
  - Owner: phases-unit (user approved held simplify item 1, via sdlc, 2026-11-02)
  - Target: `scripts/agents/agent_exec.sh`
  - Why needed: only the simplify lens removes Edit, Write and NotebookEdit; other read-only Claude launches keep them
  - Completion condition: every read-only Claude launch removes Edit, Write and NotebookEdit; the simplify-only branch in `agent_exec.sh` is deleted; a test proves the tool list for each read-only launch
  - Revealed by: the simplify-lens phase (held item 1)

- [x] **/simplify review minutes use the same clock as other reviews**
  - Closed 2026-11-08: `review-trial` reads review time from `pass_elapsed_seconds` on finished review passes, and `docs/as-built/review-regime-trial.md` ignores the former simplify fields. Nothing is left to change.
  - Owner: phases-unit (held simplify item 5; settled by standing rule: two sources for one number is a copy, sdlc 2026-11-02; next fixes)
  - Target: `scripts/direct/progress_history.py`
  - Why needed: simplify review minutes do not come from the clock the other reviews use
  - Completion condition: simplify review minutes come from `pass_elapsed_seconds` on `pass_finished` events; a test proves it
  - Revealed by: the simplify-lens phase (held item 5)

- [x] **findings.py records the user's answer over a withdrawn ruling**
  - Done in 203713092 (2026-11-02); `scripts/direct/test_findings.py` covers replacement, kept history, retries and closure.
  - Owner: phases-unit (sdlc add-on, 2026-11-02; next phase)
  - Target: `scripts/direct/findings.py` `decision` and `verdict`, with tests
  - Why needed: `decision` refuses the user's words on an item already decided, even when that ruling is withdrawn or did not come from the user. `verdict` refuses a held item after its decision is recorded.
  - Completion condition:
    1. `decision` accepts the user's words over a ruling marked withdrawn or not the user's.
    2. The history keeps both records.
    3. After a decision, `verdict` accepts a closure verdict.
    4. Tests prove each case.
  - Revealed by: simplify-empty F022 and simplify-follow F033 (phases-unit), aws Phase 8 F038-F040 (builds-unit), 2026-11-02

- [x] **The review tree check says only what it knows**
  - Closed 2026-11-08: ecbae525c deleted the tree check and its message; `scripts/direct/test_review_launcher_trees.py` requires a review with concurrent edits to pass with no such message.
  - Owner: phases-unit (sdlc add-on, 2026-11-02; next phase)
  - Target: `scripts/direct/review.sh:880,950,952` ("<reviewer> changed the working tree: <paths>"), `docs/as-built/long-lived-workers.md:150`, tests `scripts/direct/test_review_launcher_trees.py:42,56` and `scripts/direct/test_simplify_lens.py:625`
  - Why needed: in fix-rounds Phase 8 the check reported a director's own edit as "the reviewer changed docs/plans/sdlc-fix-rounds.md"; the /simplify run edited nothing. The check cannot know who changed the tree.
  - Completion condition: the message says the file changed while the review ran, and names no actor; a test proves the text
  - Revealed by: fix-rounds Phase 8 (sdlc, 2026-11-02)

- [x] **One place decides that a Claude run failed**
  - Done in Phase 32 (10e4365de, 2026-11-15).
  - Owner: phases-unit (simplify-follow lens item 6, ledger F034; settled by standing rule as a copy removal, sdlc 2026-11-02; next fixes)
  - Target: `scripts/direct/simplify_result.py`
  - Why needed: `simplify_result.py` reads `is_error` a second time; `agent_exec.sh` already owns that rule for every print run
  - Completion condition: the `result.reason` branch is deleted; `claude_result` gives only `stats`; a failed run still records `error`; a test proves it
  - Revealed by: the simplify-follow /simplify review (item 6)

- [x] **One helper reads the three review-minute numbers**
  - Done in Phase 32 (10e4365de, 2026-11-15).
  - Owner: phases-unit (user approved held simplify item 8, via sdlc, 2026-11-02: "you never have to ask me to remove duplication")
  - Target: `scripts/production/review_regime.py`, with `scripts/production/test_review_regime.py`
  - Why needed: `review_minutes`, `ux_check_minutes` and `ux_repair_minutes` each read their number with their own code
  - Completion condition: one `optional_float` helper beside `optional_int` reads the three fields; values and missing-value behavior stay the same; a test proves each field
  - Revealed by: the simplify-lens phase (held item 8)

- [x] **A repair and a checkpoint of the same phase can no longer run at the same time and lose the checkpoint's release record**
  - Done in Phase 33 (359dc5f87, 2026-11-15).
  - Owner: phases-unit (sdlc, 2026-11-08: "next, not current; the window is old and rare")
  - Target: `scripts/direct/phase_reservation.py` `_repair_command` and `committed`, with `scripts/direct/test_phase_reservation.py`
  - Why needed: both read the phase state and write it with no shared lock. A repair can overwrite the pending-release record that a checkpoint writes at the same time. The Active-restore path has the same window.
  - Completion condition: repair and committed take the phase lock around their read and write; a test interleaves them and the pending-release record survives
  - Revealed by: the Phase 21 review (adversary lens)

The next seven items come from the /simplify review of the empty-result fix (run 7c43cd7d, phase simplify-empty, `review_findings_1_simplify.txt`). sdlc approved all seven for a later phase on 2026-11-02. Do item 9 first.

- [x] **Every print-mode Claude launch runs its agents in the foreground and fails on `is_error`** (item 9; done in simplify-follow checkpoint 6518b54b, 2026-11-02)
  - Owner: phases-unit (user approved 2026-11-02, via sdlc: "if this can happen and we lose something that's fine to fix it and appyl it to all of our oneshots"; ships in the simplify-follow commit)
  - Target: `scripts/agents/agent_exec.sh`
  - Why needed: module_review, api_review and team_review can return before their background agents finish, and they record an `is_error` result as success
  - Completion condition: every `claude --print` launch sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` and records `error` with the reason on `is_error`, through one rule in `agent_exec.sh` (no per-subtask config row; sdlc 2026-11-02: no run needs the row today); one test proves each code path, and the dry runs check the variable for each launch kind (corrected 2026-11-02: this line had said "for each launch", which was the plan's wording, not the user's)
  - Revealed by: simplify-empty /simplify item 9; proof 2 items 17 and 18 are the same work (sdlc, 2026-11-02)

- [x] **Per-task Claude settings live in models.conf** (item 8; phase 35, 0b824c1db)
  - Owner: phases-unit (sdlc, 2026-11-02)
  - Target: `config/models.conf` `[direct.options]`, `scripts/agents/models_config.sh`, `scripts/agents/agent_exec.sh`
  - Why needed: the launcher checks the task name `direct.simplify` at each site; the user's rule is that tunables live in config
  - Completion condition: the launcher reads `AGENT_*` settings from `models.conf` rows through the existing registry reader, not task names; a test proves each row
  - Revealed by: simplify-empty /simplify item 8

- [x] **`remaining` and `ahead` move to note_file.py** (item 19)
  - Owner: phases-unit (user approved 2026-11-02, via sdlc: "yes"; a later phase)
  - Target: `scripts/whoami/note_file.py`, `scripts/whoami/quota_alert.py`, every caller
  - Why needed: importing `quota_alert` loads `scripts.message.send` and its large import graph for two small functions (measured 2026-11-02: `quota_alert` import about 156 ms, `note_file` about 21 ms)
  - Completion condition: both functions live in `note_file.py`; every caller imports them from there, with no copy and no re-export left in `quota_alert`; tests pass
  - Revealed by: simplify-empty /simplify item 19

- [x] **A reused /simplify result skips the shared preamble** (item 20)
  - Replaced 2026-11-02: the user decided to remove the /simplify result reuse completely (via sdlc). Asked "Remove the reuse completely, so that every /simplify review runs fresh?", the user said: "i can't imagine this is a scenario we need to conern ourselves with". The removal ships in the simplify-follow commit; this item and item 21 have nothing left to change.
  - Owner: phases-unit (sdlc, 2026-11-02)
  - Target: `scripts/direct/review.sh`
  - Why needed: a cache hit starts one bash and three Python processes before the reuse check
  - Completion condition: the lock-and-reuse check runs before the shared preamble; a review that runs keeps a correct director record; a reused result writes no new record
  - Revealed by: simplify-empty /simplify item 20

- [x] **The cache variable is not a prompt flag** (item 21; replaced by the reuse removal, 2026-11-02)
  - Owner: phases-unit (sdlc, 2026-11-02)
  - Target: `scripts/direct/review.sh`
  - Completion condition: the prompt moves to `prompt.md` once, after the failure-reason check and before the reuse check
  - Revealed by: simplify-empty /simplify item 21

- [x] **The account directory and the error stay apart** (item 22; already true: `claude_launch_environment` prints `ERROR:` on stderr and only the directory on stdout, checked 2026-11-15)
  - Owner: phases-unit (sdlc, 2026-11-02)
  - Target: `scripts/agents/agent_exec.sh`
  - Completion condition: the account step prints `ERROR: <reason>` on stderr and only the directory on stdout
  - Revealed by: simplify-empty /simplify item 22

- [x] **assign.py creates only the simplify folder** (item 23; replaced: the simplify run moved to `simplify_daily.py`, which makes only `run/simplify/<day>` with one `mkdir`, checked 2026-11-15)
  - Owner: phases-unit (sdlc, 2026-11-02)
  - Target: `scripts/direct/assign.py`
  - Completion condition: `cache = phase_directory(run, phase) / "simplify"` with one `mkdir(parents=True, exist_ok=True)` inside the `try`
  - Revealed by: simplify-empty /simplify item 23

- [x] **Simplify the simplify-lens fix: 16 copy removals and clean-ups from its own live run** (done in simplify-follow checkpoint 6518b54b, 2026-11-02)
  - Owner: phases-unit (simplify-empty live proof 2, 2026-11-02; copy removals need no approval)
  - Target: `scripts/agents/agent_exec.sh`, `scripts/agents/claude_account.sh`, `scripts/direct/assign.py`, `scripts/direct/review.sh`, `scripts/direct/simplify_result.py`, the simplify tests, `scripts/whoami/*_test_support.py`; item 10 also reaches `scripts/accounts/test_accounts.py` and two `scripts/production/*_test_support.py` files, item 12 reaches `scripts/accounts/accounts.py` (send those parts to their owners)
  - Why needed: the second live /simplify run on the fix (checkpoint 1e9f38cc) found copies and extra work; the fix landed first by sdlc's order
  - Completion condition: items 1-16 below are applied with behavior unchanged; items 19 and 20 are applied; the simplify suites pass
  - User decision, 2026-11-02 (via sdlc): the /simplify failure alert is removed, so item 19 (detached send) goes with it: "i don't recall why i thought it mattered that simplify could fail or not - it seems to me this is just another command that can run"; asked "Remove the urgent /simplify alert, so a failure is handled like any other command's failure?", the user answered "yes". A failed review stays a clear failure that the director sees and reruns. Ships in the simplify-follow commit.
  - sdlc answers, 2026-11-02: 17 and 18 belong to the item 9 entry above. 19 yes, on one condition: a failed send still leaves its reason in the status file the director reads. 20 yes: print the reason once and change the tests to match. 21 no: the saving is too small, and on reuse it skips the lens check and the director record.
  - Revealed by: simplify-empty live proof 2 (`review_findings_1_simplify.txt`, 21 items; items 17-21 held and sent to sdlc)

  The run's item text, verbatim:

  1. **Calling the quota mode in a subshell drops its exports, so the launcher writes them again**
     - File: `scripts/agents/agent_exec.sh:144-151`, `scripts/agents/claude_account.sh:27,35`
     - Change: Call `claude_launch_environment quota 2>"$selection_log"` in the current shell, not inside `$(...)`. In the quota branch, print the refusal as `ERROR: <reason>` on stderr. Delete `agent_exec.sh:149-151`, `simplify_home`, the quota clause at `claude_account.sh:27`, and `claude_account.sh:35`.
     - Reason: Lines 149-151 repeat the export block at `claude_account.sh:28-34`. If a launch variable is added there later, it will not reach this path. Only this mode returns a value on stdout. The log and stderr text stay the same.
     - Mark: `in-phase` (removes a copy).
  
  2. **The strict result rule parses the Claude log a second time, inside the shared extractor**
     - File: `scripts/agents/agent_exec.sh:31-58,75,140,194-198`, `scripts/direct/simplify_result.py:66-73`
     - Change: Move the `errors`/`is_error` collection out of `agents_claude_extract_result` and into `simplify_result.validate`. Use one scan of the result events that collects `errors`, `is_error` and `subagent_stats`. Skip lines without `"type":"result"` before the JSON decode. Remove the `task` argument, `strict`, and `extraction_failure_is_error`. A failed output write leaves an empty report, and `validate` already turns an empty report into `error`.
     - Reason: Two loops decode the same log and pick the same `result` event, and the task name is checked in both bash and Python. The final status stays `error`. The exit code of `agent_exec.sh` for `direct.simplify` goes back to the Claude exit code. `test_agent_exec.sh:272-290` and `test_simplify_result.py:197-220` change to match.
     - Mark: `in-phase` (removes a copy of the parser and a special case in shared code).
  
  3. **`assign.py` writes the prompt before `review.sh` takes the lock**
     - File: `scripts/direct/assign.py:649-663`, `scripts/direct/review.sh:223,250-273`
     - Change: Add a `prepare` subcommand to `simplify_result.py`. `review.sh` calls it after `flock` succeeds. The subcommand hashes the diff, writes `simplify/prompt.md`, and prints the cache path. On an error it exits 1 with the reason. `execute_simplify` keeps only the `SIMPLIFY_LENS` check and the pass check, then calls `execvpe` on `review.sh` with the diff path. Remove these parts:
       - the `prompt-<pid>.md` file
       - both `rm -f` lines (256, 265) and the `mv` (269-272)
       - `UNIT_REVIEW_FAILURE_REASON`
       - the self-assigning `review_error` at line 260
     - Reason: Today three environment variables carry state across the `exec`. A non-empty `UNIT_REVIEW_CACHE_FILE` is used as a sign that the prompt is a temporary file. Three files know the `simplify/` layout. The cleanup at 256/265 is written twice, and the guard at 265 is always true. The lock order, the prompt text and the failure results stay the same.
     - Mark: `in-phase`.
  
  4. **`simplify_result.py` builds file names that `review.sh` owns**
     - File: `scripts/direct/simplify_result.py:104,106,113-114,127`, `scripts/direct/review.sh:232,886`
     - Change: Give `reuse` and `finish` the arguments `--findings-file`, `--status-file`, `--log-file`, `--cache-file` and `--summary-file`. Pass them from `review.sh`, as `check` already gets its paths. Remove `--phase-dir` and the `os.environ` reads. `review.sh:886` can then use the `simplify_result` wrapper.
     - Reason: `review.sh` builds `FINDINGS_FILE`, `STATUS_FILE` and `LOG_FILE` from the pass, suffix and seat values. The Python copy of that naming rule would read the wrong files with no error if the rule changes. The agents proposed two forms; I chose explicit paths because `review.sh` owns the names.
     - Mark: `in-phase` (removes a copy).
  
  5. **The Pass / item-1 check is written twice**
     - File: `scripts/direct/simplify_result.py:77,165`
     - Change: Add `well_formed(report: str) -> bool` and call it at both lines. Line 165 becomes `if not report.strip() or well_formed(report):`.
     - Reason: The same regular expression is in two places, and line 165 calls `report.strip()` three times.
     - Mark: `in-phase` (removes a copy).
  
  6. **The launcher reads its selection log back and writes it again**
     - File: `scripts/agents/agent_exec.sh:153,192`
     - Change: Remove `claude_log_prefix`. Send the log to stderr with `cat "$log_file" >&2`. Clear the log with `: > "$log_file"` only when the task is not `direct.simplify`, then append the Claude output.
     - Reason: The code writes the log, reads it back with `$(cat)`, adds `$'\n'`, and writes it again. The log and stderr content stay the same.
     - Mark: `in-phase`.
  
  7. **`failure_reason` takes arguments that some callers fill with placeholders**
     - File: `scripts/direct/simplify_result.py:25-32,63,65,127-129`
     - Change: Add `log_errors(log) -> str`.
       - Line 63 becomes `return log_errors(log) or "Claude returned an empty simplify report"`.
       - Line 65 becomes `return report.removeprefix("ERROR:").strip()`.
       - Remove the `fallback` parameter.
       - In `finish`, read the log only when `reason` is empty and the report does not start with `ERROR:`.
     - Reason: `exit_code=1` at line 63 has no effect, and only line 63 uses `fallback`. `finish` reads the full log (up to 3 MB) even when it already has a reason. The returned strings stay the same.
     - Mark: `in-phase`.
  
  8. **`conf` is imported inside two functions**
     - File: `scripts/direct/simplify_result.py:37,157`
     - Change: Import `conf` and `failure_detail` once at module level, after the `sys.path` insert.
     - Reason: The same import is written twice. `conf` reads `CONF_DIR` when it is called, so behavior stays the same.
     - Mark: `in-phase`.
  
  9. **`SIMPLIFY_AGENT_COUNT` repeats "four agents", which the prompt already states**
     - File: `config/direct.conf:90`, `config/review/simplify.md:3,5`
     - Change: Replace the key with one list, `SIMPLIFY_AGENTS=reuse,simplification,efficiency,altitude`. `assign.py` writes the list into the standing prompt line, and `validate` uses its length.
     - Reason: Any value other than 4 contradicts the prompt and fails every run. Adding a fifth agent today needs edits in two files. The simplification agent marked this held because it removes a setting. It removes a copy, so it is in-phase.
     - Mark: `in-phase` (removes a copy).
  
  10. **`stored_room` sits in a heavy fixture module, and three more copies of it exist**
      - File: `scripts/whoami/account_test_support.py:21,32`, `scripts/whoami/quota_alert_test_support.py:88-97,281-282`
      - Change: Move `stored_room` into `account_test_support.py`.
        - Make it take `resets: datetime`, which removes the date → days → date round trip.
        - Replace its folder and file write with `usage_store.write(saved)` from `usage_store.py:434`.
        - Delete the method `QuotaReminderFixture.stored_room` (281-282), which has no callers.
        - Make these three copies call the moved function:
          - `scripts/accounts/test_accounts.py:667-674` (`seed_room`)
          - `scripts/production/add_unit_test_support.py:315-322` (`quota_reading`)
          - `scripts/production/add_showrunner_test_support.py:192-196`
      - Reason: Each copy writes the same fresh weekly reading by hand. The low-level sign-in fixture now imports `quota_alert`, `showrunners`, `push_texts` and more, which `test_simplify_lens.py`, `test_simplify_result.py` and `test_agent_exec.sh` all load. The three outside files go to their owners.
      - Mark: `in-phase` (removes copies).
  
  11. **`write_claude_account` repeats the account setup in `configure_claude_roles`**
      - File: `scripts/whoami/account_test_support.py:23-31`, `scripts/whoami/quota_alert_test_support.py:290-295`
      - Change: Split out a function that creates the account without a quota reading. Call it from `write_claude_account` and from the loop in `configure_claude_roles`. Build the note name with `note_file.note_name(label)`, not `f"{label}.md"`.
      - Reason: `accounts.setup`, the note, and `.claude.json` with `oauthAccount` are written in both places.
      - Mark: `in-phase` (removes a copy).
  
  12. **The quota mode writes account policy in a shell heredoc**
      - File: `scripts/agents/claude_account.sh:13-22`; `scripts/accounts/accounts.py:1823-1825,1841-1843,1854-1856`
      - Change: In `accounts.py`, add one prepare-or-refuse step and a `claude_account_with_room(now)` that raises `AccountsError`, as its sibling functions do. The quota branch then becomes a one-line call, like the other modes. Keep the `simplify: Claude account <label>` line in the launcher so the stderr text stays the same.
      - Reason: `claude_account.sh:2` says "keep account policy in accounts.py". The prepare-then-refuse block is now written four times. The altitude agent marked this held. It removes a copy, so it is in-phase. `accounts.py` is outside the phase, so it goes to its owner.
      - Mark: `in-phase` (removes a copy).
  
  13. **`test_simplify_lens.py` runs about 6 more full launches than its checks need (about 2 s each)**
      - File: `scripts/direct/test_simplify_lens.py:250-423,509-580`
      - Change:
        1. Merge test 354 into test 570. Add the `review_pid_simplify == process.pid`, `returncode == 143` and `status() == "error"` checks to test 570.
        2. Merge test 393 into the `""` subtest of test 509. Add the `"empty simplify report"` stderr check there.
        3. Merge test 414 into the first launch of test 283. Pass an explicit `reset`.
        4. Drop the second launch in test 250. Check `--repeat-minutes 37` and `--to Morty` on the single message.
        5. Drop the middle launch in test 268.
        6. Drop the second launch in test 340.
        7. Keep test 327. It is the only check that the target is read at each launch.
      - Reason: These cost about 12-16 s on each run of a file that takes 113-130 s. Every check is kept.
      - Mark: `in-phase`.
  
  14. **`ClaudeQuotaSelectionTests` tests the picker rules again**
      - File: `scripts/direct/test_simplify_result.py:158-174`
      - Change: Keep only the `(90, 25)` subtest, which checks the wrapper output: exit 0, the directory on stdout, and the label on stderr. Delete the other two subtests. Delete lines 162-163, which write the same values as the first subtest.
      - Reason: Each subtest starts bash plus a Python process that imports `accounts.py`. `test_accounts.py:7694-7716` already checks the soonest-reset and zero-room rules, and `test_simplify_lens.py:414` runs the zero-room case end to end.
      - Mark: `in-phase`.
  
  15. **Two assertions check a path that no code creates**
      - File: `scripts/direct/test_simplify_lens.py:266,325`
      - Change: Delete `assertFalse(self.phase_file("simplify/failures").exists())`.
      - Reason: They guard a failure folder from an earlier design. A reader will look for a folder that does not exist.
      - Mark: `in-phase`.
  
  16. **Two test lines do type conversions that are not needed**
      - File: `scripts/direct/test_simplify_lens.py:109-112,584`
      - Change: Make `claude_quota(..., left: float)` take a number, and pass `100` and `0`. Use `cast(int, ...)` without the extra `int(...)`.
      - Reason: The callers pass numbers as strings that are then converted, and line 584 converts the value twice.
      - Mark: `in-phase`.
  
  17. **Background tasks are disabled for `direct.simplify` only**
      - File: `scripts/agents/agent_exec.sh:139-141,161`
      - Change: Add `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` to every Claude `--print` run. Or read it from a per-subtask row in `[direct.options]` (for example `claude_background_tasks.simplify=off`), following the `codex_service_tier.<subtask>` pattern at `agents_config.sh:529-531`.
      - Reason: Every Claude print run has the same cause. Any task that `[assignments]` moves to Claude would lose its agent results with no report.
      - Mark: `held-for-decision` (changes other Claude runs, or reaches `agents.conf`).
  
  18. **The `is_error` rule covers only one task**
      - File: `scripts/agents/agent_exec.sh:42-58`
      - Change: Apply the `errors`/`is_error` rule to every Claude task: write `ERROR: <reason>` and return 1.
      - Reason: Other Claude runs still record success for an `is_error` result when Claude exits 0. Item 2 removes the special case inside the phase. This item is the general rule for the other runs.
      - Mark: `held-for-decision` (changes other Claude runs).
  
  19. **The failure message send blocks the review exit**
      - File: `scripts/direct/simplify_result.py:49-53`, called at line 131
      - Change: Start `send.py` detached with `start_new_session=True` and log its output under `simplify/`. Write the status before the send.
      - Reason: With no timeout, the busy, stop (exit 143) and failure exits can each wait up to about 50 s for the relay.
      - Mark: `held-for-decision` (a send failure would no longer print on stderr, which `dual_review.md:70` and `test_simplify_lens.py:340-352` require).
  
  20. **One failure reason prints up to three times**
      - File: `scripts/agents/agent_exec.sh:54,146`, `scripts/direct/review.sh:228`, `scripts/direct/simplify_result.py:130`
      - Change: Make `simplify_result finish` the only place that prints the reason. For `direct.simplify`, `review_error` only stores it.
      - Reason: The same reason prints from three layers, each with its own prefix.
      - Mark: `held-for-decision` (changes stderr that tests check).
  
  21. **The reuse and busy exits run start-up work first**
      - File: `scripts/direct/review.sh:125,199,250-273`
      - Change: Move the lock-and-reuse block above the lens check at line 125.
      - Reason: About 0.1-0.15 s and two Python starts on each reuse or busy launch. The efficiency agent says this saving alone is too small to justify the change.
      - Mark: `held-for-decision` (skips the lens check and `record-director` on these exits).
  

- [x] **Simplify the simplify-follow fix: 15 items from its live proof** (phase 36, 011a760df: items 3, 5, 6, 7, 10, 12 applied; the rest already gone)
  - Owner: phases-unit (simplify-follow live proof, 2026-11-02; copy removals need no approval; items 13, 14 and 15 are marked held: ask why each exists before any question goes to the user)
  - Why needed: the live /simplify run on the simplify-follow tree (4 of 4 agents completed) found copies and extra work. The tree changed twice during that run, so check each item against the current tree first.
  - Completion condition: each item is applied, or found already done, or answered; the simplify suites pass
  - Revealed by: simplify-follow live proof (`review_findings_1_simplify.txt`, 15 items)

  The run's item text, verbatim:

  1. **`scripts/direct/review.sh:260-262`: for simplify, each status write starts a Python process**
     - Change:
       - Make the shared `write_review_status` (`review.sh:229-231`) atomic for every lens: write `"${STATUS_FILE%/*}/.${STATUS_FILE##*/}.$$.tmp"`, then `mv -f` it over `${STATUS_FILE}`.
       - The dot prefix keeps the temp file out of the `review_status*` glob at `roster.py:1169`.
       - Delete the override, the `status` subcommand in `simplify_result.py` `main`, and three tests: `test_phase_artifacts.py:59`, `test_progress_history.py:5409` and `test_roster.py:1411`.
     - Reason:
       - One shared function is redefined for one task.
       - A successful launch starts 3 to 5 more interpreters, about 40 ms each, with 2 fsyncs each.
       - The three tests write the same bytes that existing tests write. The roster test writes the adversary file, not the simplify file.
       - The status content stays the same.
       - `test_progress_history.py` belongs to a peer, so send that deletion to its owner.
     - Mark: `in-phase` (removes a copy).
  
  2. **`docs/direct/dual_review.md:61`: the "busy run produces `error`" clause is stale**
     - Change: Remove "or a busy run" from the line.
     - Reason: A busy launch prints its reason, exits 0 and writes no status (`review.sh:265-267`). Line 69 of the same doc says this, so line 61 contradicts it.
     - Mark: `in-phase` (makes the doc match the code).
  
  3. **`docs/as-built/agent-registry.md:518-522`: a simplify block in the agent registry**
     - Change:
       - Delete lines 518-522: the extra blank line and three sentences.
       - Move the list of status values (`preparing`, `reviewing`, `reviewed`, `error`) into `dual_review.md:68`.
     - Reason:
       - The block repeats `dual_review.md:67-69`.
       - It sits after an unrelated Codex paragraph.
       - Line 520 still names a cache that no longer exists.
     - Mark: `in-phase` (removes a copy).
  
  4. **`docs/direct/dual_review.md:58`, `:51` and `:65`: the same facts appear twice**
     - Change:
       - Replace line 58 with a pointer to the `claude` bullet at `agent-registry.md:120-125`.
       - Merge line 51 into line 65.
     - Reason:
       - Line 58 repeats a rule for every launch in a doc for one lens.
       - Lines 51 and 65 both say that `SIMPLIFY_AGENTS` names the agents.
     - Mark: `in-phase` (removes a copy).
  
  5. **Hand-written copies of `create_claude_account` are still in the tree**
     - Where:
       - `scripts/notify/test_review.py:153` and `:156-157`
       - `scripts/notify/test_review.py:1492-1495`
       - `scripts/production/add_showrunner_test_support.py:403-406`
       - `scripts/agents/test_agent_exec.py:118-122`
     - Change: Call `create_claude_account(label, login)` from `scripts/whoami/account_test_support.py`. In the `test_review.py` setup, make the call after the environment patch at line 154. In `add_showrunner_test_support.py`, keep the `projects` write at line 408.
     - Reason: Each site writes the note, runs `accounts.setup` and writes `.claude.json` by hand. Line 406 is written again at line 408.
     - Mark: `in-phase` (removes copies; send the files outside the phase to their owners).
  
  6. **`scripts/production/add_unit.py:1202-1204`: a prepare-or-refuse copy**
     - Change: Use `_ = accounts.prepare_claude_launch(conversation.account, resume=True)`.
     - Reason: The diff moved this step into `accounts.prepare_claude_launch`. The `try` at line 1210 already changes `AccountsError` into `Refusal` with the same text.
     - Mark: `in-phase` (removes a copy; outside the phase, so send it to the owner).
  
  7. **`scripts/accounts/test_accounts.py:7268-7271`: `PickerTests.reading` repeats the store-write steps of `stored_room`**
     - Change: Add `store_usage(tool, login, usage)` to `account_test_support.py`. Call it from `stored_room` (lines 21-25) and from `reading`.
     - Reason: The diff wrote the lock, load, key and write steps in two places. Only the usage object differs.
     - Mark: `in-phase` (removes a copy).
  
  8. **`scripts/production/test_add_showrunner.py:734-739`: a hand-written edit of `usage.json`**
     - Change: Use `stored_room("main@example.invalid", 0, <reset>)` inside `patch.dict(os.environ, self.env)`. Then remove the `usage_store` import and the cast if nothing else uses them.
     - Reason: This is a third way to write the store in this file, and it runs without the lock. Lines 473-474 and 552 already use `stored_room`.
     - Mark: `in-phase` (removes a copy).
  
  9. **`scripts/direct/test_simplify_lens.py:176`: the test repeats the failing launch of the test at line 160**
     - Change: In the test at line 160, write `Pass` to the findings file and the summary file before the launch. Add `assertNotIn("Pass", report)`. Delete the test at line 176.
     - Reason: The first launch at line 176 only puts `Pass` in the files. The merge saves one full launch, about 2 s.
     - Mark: `in-phase` (removes a copy).
  
  10. **`scripts/agents/agent_exec.sh:19-24`: `agents_claude_extract_result` is a one-line wrapper with one caller**
      - Change: At line 148, call `"$PY" "$script_dir/claude_result.py" "$log_file" "$output_file" || extraction_code=$?`. Delete the function. Move its comment to line 115.
      - Reason: The function finds the script directory again, but `script_dir` already holds it. Its comment describes line 115, not the function.
      - Mark: `in-phase`.
  
  11. **`scripts/direct/simplify_result.py:94`: `.splitlines()[0]` reads a status file that has one line**
      - Change:
        - Use `.strip()`, as the code did before the phase.
        - Change `test_simplify_lens.py:144` and `:480` back to `.strip()`.
      - Reason: This is left over from a design that put two lines in the file. `.strip()` also does not raise `IndexError` on an empty file.
      - Mark: `in-phase`.
  
  12. **`scripts/direct/simplify_result.py:67`: the agent names render as `reuse,simplification,efficiency,altitude`**
      - Change: Use `", ".join(...)`, and update the expected prompt in `test_simplify_result.py`.
      - Reason: The standing prompt is prose. Beautiful: one style of text.
      - Mark: `in-phase`.
  
  13. **`scripts/direct/review.sh:270`: only simplify writes the status `preparing`**
      - Change: Write `reviewing` for the prepare step, or keep one shared list of the running values.
      - Reason: The shared readers (`roster.py:1183`, `progress_history.py:2598`) treat every value other than `reviewing` as not running, so each lens has its own status values.
      - Effect: The readers count the prepare step as running work.
      - Mark: `held-for-decision` (changes behavior).
  
  14. **`scripts/direct/simplify_result.py:146`: the `well_formed` condition in `check` is left over**
      - Change: Write `ERROR: {reason}` each time `reason` is set, and remove the condition.
      - Reason: `finish` (lines 99-100) now writes `ERROR: <reason>` over the findings file on each error. A malformed report therefore never reaches the director.
      - Effect: For a failed malformed report, the turn record's raised count (`count_turn_findings`, `review.sh:460`) becomes 0 instead of the report's count of numbered lines.
      - Mark: `held-for-decision` (changes behavior).
  
  15. **`scripts/direct/test_simplify_lens.py:349`: the rejected-launch test runs a full owner launch through a Python shim, about 3 s**
      - Change: In the busy test at line 337, which holds the lock in the test process, fill the report, status and summary files with known bytes. Launch once and compare the bytes. Delete the test at line 349.
      - Effect: The suite no longer checks that the owner finishes after a rejection.
      - Mark: `held-for-decision` (removes a check).
  
  ## Agent results
  
  - **reuse**: items 3, 4, 5, 6, 7 and 8.
  - **simplification**: items 1, 3, 4, 7, 10 and 14. It also found three items that are gone at 19:57 and dropped them:
    - `SIMPLIFY_FAILURE_START_SECONDS` had no effect, because `ready=lambda: True` makes the `within` limit unreachable.
    - A delivery failure was written to two diagnostic files.
    - The cache path had an `unprepared.json` placeholder, and every subcommand required all seven options.
  - **efficiency**: items 1, 9 and 15. It dropped two items:
    - The `test_agent_exec.sh` table is already down to 4 runs.
    - Import `conf` inside its functions: plan item 8 already settled module-level imports.
  - **altitude**: items 1 and 13. It dropped one item: the `review_error` override for simplify. Plan item 20 chose that design, so that `simplify_result finish` alone prints the reason.
  - **Merge check (director of this review)**: items 2, 11 and 12, and the stale cache text in item 3.