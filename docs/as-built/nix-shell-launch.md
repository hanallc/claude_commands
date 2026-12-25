# Nix shell launch and recovery

A worktree can have `DIRENV_*` variables while its `.envrc` is still blocked.
That process never entered the nix shell. Native links can fail with errors
such as `mold: cannot find gbm`. A running Claude process cannot replace its
environment. Launchers check the shell before starting the agent.
Existing sessions do not restart automatically when they become idle.

## Launch helper

`scripts/lib/nix_env.py` uses only Python's standard library on Linux and macOS.
`ensure(directory: Path, base_env: Mapping[str, str] = os.environ)` returns one
of three immutable named tuples:

| Result | Meaning |
| --- | --- |
| `Loaded(env, envrc)` | The nearest `.envrc` loaded and the result has a nonempty `IN_NIX_SHELL`. |
| `NoEnvrc(env)` | No ancestor has `.envrc`; `env` is a copy of the caller's environment. |
| `Refused(reason)` | Loading, approval, decoding, or nix shell proof failed. |

It searches the start directory and then its parents. Resolved `.envrc` files
under the default trusted roots `~/rust`, `~/worktrees`, and `~/.claude*` are approved with
`direnv allow <envrc>`. Linked worktrees outside those roots are also approved
when their `.git`, `commondir`, and `gitdir` back pointer prove registration by
a repository under a trusted root, using file reads alone.
Style-sync lint uses `copies.standing`, a numbered copy at `<roots.build>/<repository>/<unit>/<N>`.
Copy trust requires a copy lease whose source checkout is under a trusted root.
The copy's `.envrc` must match the `.envrc` of the recorded commit byte for byte.
A folder outside a numbered copy gets only the general rules.
Forged links still require explicit approval.

Standing copies under the configured copies root (`build_folders.conf` `roots.copies`: `/tmp/claude/copies` on natedev
and on the Mac) at `<pair>/<copy>` also qualify.
Task clones from `copies.py clone` qualify with the same proof. The clone is in a unit folder of `roots.build`. An older clone is a direct child of `roots.build`.
The `.envrc` must be a regular file at the checkout root.
`copy_record.record_path` finds a standing copy's record inside the copy.
For a task clone, it reads the record inside the clone and requires `test_hana_clone: true`.
In the build root, `clone_path` must also match the folder path. Older scratch and session clones still qualify.
`copies.py clone` records the checkout HEAD as `source_commit` after its Git reset.
`registered_copy` requires a readable `copy_record.Registered` record.
Its `source_path` must resolve to a directory under a trusted root.
A `copies.py run` snapshot qualifies with the same proof, at any location. Its checkout is `<tool folder>/source`.
`copy_record.snapshot_source` reads the `snapshot-origin.json` binding beside the checkout.
The folder that holds the binding must belong to the user, and no group or other user can write in it.
The binding must name that checkout and a full commit id.
Its `repository` and `source_commit` take the place of the record fields.
A snapshot whose `.envrc` differs from `source_commit`, from a worktree edit or a merge, requires explicit approval.
Git resolves `.envrc` at `source_commit` and hashes the copy's file with `hash-object --no-filters`.
Approval requires equal blob hashes.
Both Git commands run in the trusted source repository without `GIT_*` environment variables.
The copy supplies no Git configuration or filters.
Missing, malformed, unreadable or mismatching evidence requires explicit approval.
Older clones without `source_commit` do not qualify. Copies and clones outside the configured copy locations do not qualify.
`scripts/lib/copy_record.py` uses only the standard library.
Importing it does not reach scratch or herdr.
The helper imports it only when it checks a copy.

Linux accepts a source without `.envrc` in a direct child of the scratch root or a verified build clone.
The readable task record must contain `generated_source: true`.

This rule checks only `.envrc`. Files it loads, including `flake.nix`, are not
checked and may differ from the source commit.

Files elsewhere require existing explicit approval;
a blocked-file refusal names the `direnv allow <path>` command. Each direnv
command uses `command_timeout_seconds`, which starts at 600 seconds. `direnv export json` runs in the requested
directory with the supplied base environment. Strings replace variables;
JSON null removes them. Failures retain direnv's last stderr line. The proof
failure is `nix_env: <dir>: .envrc loaded but no nix shell (IN_NIX_SHELL unset)`.
An empty successful export means no variables changed: the caller's environment
is retained and still must supply the `IN_NIX_SHELL` proof.

`nix_env.py ensure <directory>` prints the full environment as one JSON object
and exits 0, or prints one `nix_env: ...` stderr line and exits 1.
`nix_env.py exec <absolute program> [args...]` ensures its current directory and
uses `os.execvpe` with that environment. A relative program is a usage error
(exit 2), preventing a PATH wrapper from finding itself by a bare name.
For `Loaded`, exec sets `NIX_ENV_ENVRC` to the resolved `.envrc` path; for
`NoEnvrc`, it removes an inherited `NIX_ENV_ENVRC`. The `ensure` API and its
JSON output keep their existing environment-diff behavior; only `exec` adds
or clears this provenance marker.
Launchers use `resolve_program` to find the absolute path before calling `exec`.

## Launch paths

| Path | Integration |
| --- | --- |
| `herdr/herdr.py` | `launch_agent` calls `ensure(cwd, base_env)` before `open_tab`. If the shell check fails, Herdr reports the failure and starts with the base environment. |
| `production/add_unit.py` | Unit launches use `launch_agent`. Account moves and watchdog recovery use the shared stop and resume path. |
| `production/add_showrunner.py` | Child showrunners use `launch_agent`. |
| `agents/restart.py` | Record-driven restarts prepare the saved cwd and account environment before `restore_server`, then use `launch_prepared_agent`. Refusal retains the record. |
| `agents/stop_resume.py` | Shared resume runs the account exec command in the session's pane. The exec path prepares the launch shell. |
| `herdr/herdr_sessions.py` | Standalone starts and resumes use `launch_agent`. |
| `direct/claude_worker.py` | Calls `nix_env.ensure` once in the assign process. The settings and the Claude start use the same loaded environment. |
| `agents/agent_exec.sh` | Claude and Codex runs use `exec` in the requested directory. Codex gets the selected account after the shell loads. |
| `accounts/accounts.py` | `exec` calls `launch_shell_environment(cwd)`. The helper restores the caller's `HOME`. On a shell refusal, it prints `accounts: anomaly: <reason>` and starts with the caller's environment. |
| `cli_agent/cli_agent.sh` | Claude and Codex launches use `exec` in the caller's directory. Codex gets the selected account after the shell loads. |
| `notify/review.py` | Loads the current directory's env before the Claude reviewer starts; refusal returns an unreviewed result. |
| `hana_shot/hana_shot.py` | A launch uses `exec` in the Hana folder when that folder has `.envrc` and `direnv` is installed. It passes on the caller's numbered copy lock only when that lock holds the Hana folder. |
| `make_a_worktree/direnv_allow.sh` | Thin, silent-on-success `ensure` call; failure retains the helper's stderr and exit status. `commands/make_a_worktree.md` requires stopping on failure. |

`herdr agent start --help` and the herdr adoption documentation specify that
`--kind claude` selects the executable itself. Prefixing its argument list with
a wrapper would pass that wrapper to Claude as an argument. The integration
therefore passes the loaded environment through the new pane's `--env` values.
Before loading, it removes inherited caller account, pane, Codex and unit
identity variables and the caller's `SHELL`; explicit launch account and unit
marks are then applied. Herdr retains ownership of its pane shell and identity.
Account moves also pass their explicit variable removals through the choke
point; inherited values and direnv exports cannot put those variables back.
The existing `start_agent` APIs retain their signatures and prompt proof.

Before tool setup or record access, `verify.sh` repairs a missing nix shell.
When `IN_NIX_SHELL` is empty or unset, it sets `VERIFY_NIX_ENV_REEXEC` and re-execs
once through the sibling `lib/py -S` and `nix_env.py exec`, preserving the absolute
script path, cwd and every original argument, including empty arguments. The
helper owns the nearest `.envrc` search, including ancestors, and runs direnv
export at most once. In the re-run, shell proof triggers one stderr notice;
no `.envrc` means no direnv call or notice. A helper refusal exits nonzero with
only its `nix_env:` line before verification runs. A caller already in the nix
shell takes the original path silently. If the re-run loses shell proof while
`NIX_ENV_ENVRC` still names the loaded file, it refuses with one line instead
of another re-exec. The internal marker is removed before tool setup.
The final command's exit status passes through.
`user_clock` runs `user_zone.py` with `python3 -S`; that helper and `/zone` share
the `stored_zone` configuration reader.

Launch scan: `scripts/lib/test_claude_launch_scan_sources.py` runs the scanner in
`scripts/lib/test_claude_launch_scan.py` over the scripts. The scanner checks Python process calls
whose argv starts Claude, Codex or `herdr agent start`, typed `start_agent`
calls for either agent kind, and shell launch lines. Queries such as `--help`
and `agents` do not count as starts. Each Python scope must call `nix_env.ensure`,
contain a `nix_env.py` command string, or call a same-module guard by bare name.
A top-level function is a guard when its own body calls `nix_env.ensure` or
`loader.ensure` with `loader` assigned from an expression containing
`import_module("...nix_env")`, including casts; calling another guard propagates
that status until no more guards are found. Nested functions and classes are
excluded from each body's scan, and methods and other-module attribute calls
do not establish module guards. Shell starts use `nix_env.py` or `accounts.py exec --bare`.
Only `agent_program.py` can use `command -v`, `which`, or `shutil.which` to look up an agent.

## Agent operation environment

`nix_env.py exec` filters its final environment immediately before `os.execvpe`.
The [model registry boundary](agent-registry.md#agent-environment-boundary) defines which operation values the filter removes.
Helpers retain these values until the agent starts.

## Bare starts

`scripts/accounts/bin/claude` and `scripts/accounts/bin/codex` call `accounts.py exec --bare`.
Login shells on both machines put `scripts/accounts/bin` before `~/.local/bin` on `PATH`.
The nixos repo sets it in `modules/linux/shell.nix` and `modules/darwin/shell.nix`.
`--bare` keeps the caller's account and passes the original arguments to the executable.
It also keeps the caller's `CLAUDE_CODE_REMOTE_MEMORY_DIR`.
Each bare start checks the shell in its current directory.
A bare start in a Herdr pane checks the shell again after Herdr's check.
`resolve_program` skips launchers and returns the full path to the executable.
An explicit `CLAUDE_BIN` or `CODEX_BIN` override must resolve to an executable before the shell loads.

## Configuration

The helper reads `config/nix_env.conf` through `scripts/lib/conf.py` when an operation needs a setting.
`command_timeout_seconds` limits direnv commands and Git proof commands.
`trusted_home_folders` and `trusted_home_prefix` select folders that permit automatic approval.
