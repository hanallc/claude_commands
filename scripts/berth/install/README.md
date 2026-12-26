# cargo-berth hook material

The canonical, durable copies of the three hook wrappers. They run from this
directory; nothing copies them anywhere. Edit them here and every repository
picks the change up on its next hook invocation.

- `hooks/berth_pre_edit.sh` — `PreToolUse` edit authorization.
- `hooks/berth_post_bash.sh` — `PostToolUse` drift observation.
- `hooks/berth_session_start.sh` — `SessionStart` board read.

The pre-edit wrapper invokes `scripts/hooks/pre-tool-use-berth.py` for Claude edits.
The same Python hook checks a unit's Codex `apply_patch` edits.
The hook uses the stored work name for the edited checkout.
When several pieces of work share a checkout, exactly one files list must cover the edited path.
The first edit in a checkout without open work claims ad hoc work there.
The hook records the acquired reservation as `Active`.
A `left_unmapped` answer can name a sibling phase's reservation.
The hook allows that edit and records no reservation for it.

For a non-unit Claude session, the Python hook passes the original request to `cargo-berth hook pre-tool-use`.
The native hook uses the session ID from that request.
`scripts/hooks/codex_hooks.py install` registers and trusts the Codex pre-edit hook.

Claude and Codex allow an edit when the hook does not end before their limit (Codex: 30 seconds, Claude: 600 seconds).
So the pre-edit hook ends its steps after 25 seconds for Codex and after 90 seconds for Claude.
It then refuses the edit and gives the reason.
The agent waits one minute and makes the same edit again. After three such refusals, it tells its unit director.
On natedev, this time includes the start of the hook.
A claim that cargo-berth made before the limit is valid, and the same edit records it.
A fault in the time limit stops no edit: the check then runs with no limit.
A fault in the check itself refuses each Codex edit and each edit of a bound Claude role.
The repair arrives with git, which no edit hook stops. For Claude, `CARGO_BERTH_BYPASS=1` also allows the edits.
No hook has `onFailure` set to `block`: then one fault that stops the start of the hook would refuse each edit.

`scripts/hooks/post-tool-use-berth.py` reports a unit worker's Bash commands after they run.
It gives the payload to `cargo-berth hook post-tool-use`, with the worker's work name as the session.
cargo-berth compares the worktree with its saved fingerprint, so a command that changed no file claims nothing.
cargo-berth widens or claims a changed path itself.
When the response sets `berth.stop`, the hook stops the turn with cargo-berth's reason.
A stop only for an overlap with another worktree is a notice, and the worker continues.
That notice has the report of cargo-berth first. The hook then checks each changed path again and adds the result.
The hook reads the causes in `berth.stop_causes`. For an older cargo-berth without that field, it reads the lines of the text.
A stop with a cause that the hook does not know stays a stop.
Any other response goes to the worker as context.
When cargo-berth exits 0 and prints nothing, the hook claims nothing for a read.
The earlier check gets each new changed path and applies the refusals that need no claim.
The hook reads `cargo-berth board`. A path that only another worktree holds is an overlap: the hook names it in a notice and asks no check.
Only two kinds of path go to `cargo-berth check`.
The first kind is a path that this worktree and another worktree hold.
The second kind is a path that this worktree released and then wrote again; the check claims it.
A plain, a kept (`--keep-work`) and an abandoned release all count.
The hook records the content of a released path, so a `touch` or a `chmod` that Git does not record makes no claim.
The first check of a Codex session has no recorded content, so there the change time decides.
For each overlap, the worker continues without a claim or an order. The next shell command checks the paths again.
The shell and edit hooks share a record for each session and checkout. They name each reservation once per file.
A notice names only new holders. A holder counts as new if the shell hook saw it release the file.
The hook keeps the full notice for unknown holders or an unclear check of free paths.
It keeps all reports from cargo-berth, alerts, refusals and stops.
`berth.foreign_held_files` names the changed files that other work protects now. The hook checks each of them again until one check is clear, also after an earlier command checked it.
A file that leaves the list and comes back gets a new check.
The hook ends its steps after 25 seconds, before Codex ends it. It clears its record of the checked paths, so the next command checks each path again.
This clear has a limit of 2 seconds. When this clear does not end or fails, the hook does not start it again. Its text says that the next command can skip a file. A failed write of the record after the check gives the same text.
After a fault in its check, it does the same and names the fault. The worker gets the answer of cargo-berth in each case, and a stop stays a stop.
When the board is not readable, each new changed path goes to `cargo-berth check`.
When the response has no `berth.stop` (an older cargo-berth, a failed call or output that is not readable), the hook runs the earlier check.
That check gives the changed paths from `git status` to `berth_edit_check.check_edit`, and a refusal stops the turn.
The hook runs in a director session and in each unit worker pane; a worker pane has `CARGO_BERTH_SESSION_ID` and no `CLAUDE_CODE_SESSION_ID`.

Known gap: Codex sends no `PostToolUse` after a shell command that fails (Codex 0.179 `core/src/tools/registry.rs`, the post-hook payload needs a successful result).
A change that such a command leaves in the worktree is found at the next successful command, because both checks read the worktree, not the command.
`scripts/hooks/codex_hooks.py install` registers and trusts it as a Codex `PostToolUse` hook on `Bash`.

Each wrapper checks for `cargo-berth` on PATH.
The pre-edit wrapper honors `CARGO_BERTH_BYPASS=1` before it checks for the binary.
The bypass allows the edit and records a pending bypass in the repository.
Without the binary, the pre-edit wrapper refuses the edit.
The other wrappers report how to install the binary.

## Engine

This directory owns the engine refresh as well as the canonical wrappers. Run
one command from any checkout of the `cargo-liner` repository:

```sh
$HOME/.claude/scripts/berth/install/install.sh /path/to/cargo-liner
```

The command builds `cargo-berth`, installs it in
`${CARGO_HOME:-$HOME/.cargo}/bin`, and restores the preceding engine if
publication fails.

As its last step, the command runs the installed-hook check, `scripts.berth.tests.check_installed_hooks` (5 tests), from the checkout root.
The installer creates the test folder in the scratch root and removes it when the check ends.
After a hard stop, the hourly cleanup knows the folder and puts it on its list.
The output shows each failed test.
A failed check makes the command exit 1. The new engine stays installed.
## Registration

Register the three absolute paths once, in `~/.claude/settings.json`:

    "hooks": {
      "PreToolUse":   [{ "matcher": "Edit|Write|NotebookEdit",
                         "hooks": [{ "type": "command",
                                     "command": "$HOME/.claude/scripts/berth/install/hooks/berth_pre_edit.sh" }] }],
      "PostToolUse":  [{ "matcher": "Bash",
                         "hooks": [{ "type": "command",
                                     "command": "$HOME/.claude/scripts/berth/install/hooks/berth_post_bash.sh" }] }],
      "SessionStart": [{ "hooks": [{ "type": "command",
                                     "command": "$HOME/.claude/scripts/berth/install/hooks/berth_session_start.sh" }] }]
    }

That registration is global, so the wrappers run in every session. **Enrollment,
not registration, decides which repositories they act on**: an unenrolled
repository reports `unconfigured` and every wrapper stops there. `cargo-berth
init` is what opts a repository in, and it leaves `.claude/config/berth.toml`
— naming that repository's trunk — as the only per-repository file. A linked
worktree needs nothing of its own; it shares the enrolling repository's ledger
through the common git directory.

Do not copy these scripts into a repository. A copy stops receiving fixes made
here, and a wrapper naming an engine that is no longer the installed one is the
condition these three exist to report rather than to reproduce.

`/sync` is registered the same way and for the same reason: once, at
`~/.claude/commands/sync.md`, so a contract change is edited in one place.

## Removal

Delete the three entries from `~/.claude/settings.json`. Leave this directory
alone — the scripts are the canonical copies, not an installation artifact, and
removing them breaks any settings file still naming them.
