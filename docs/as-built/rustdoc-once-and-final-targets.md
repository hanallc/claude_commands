# Rustdoc at the checkpoint and an example-free final test build

## What it is

`verify.sh doc` checks the staged tree before a Cargo checkpoint commit.
The checkpoint hook requires a passing record for that exact tree.
Workers run lint separately, without rustdoc.
`verify.sh final` checks all workspace targets, then runs nextest without linking examples.
The example scan refuses tests inside examples before a build starts.

## How it works

### Files

| File | Role |
| --- | --- |
| `scripts/direct/verify.sh` | The `doc` verb and its staged-tree checkout, `doc_tree`, `doc_record`, `lint` without rustdoc, `final`, the metadata helpers, and the header and usage text for each. |
| `scripts/lint/invoke.sh` | `invoke_doc`: `RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --jobs ${LINT_DOC_JOBS:-8}`. |
| `scripts/hooks/pre-tool-use-checkpoint-doc-gate.py` | The checkpoint doc gate. |
| `scripts/hooks/checkpoint_gate.py` | Supplies the command parser and the message and tree readers for both checkpoint hooks. |
| `settings.json` | Registers the doc gate as a `Bash` PreToolUse hook, directly after the change-review gate. |
| `config/lint.conf` | `doc=on` still exists. It controls only a standalone lint-CLI doc run; `verify.sh doc` ignores it. |
| `commands/unit/checkpoint.md` (`<CheckpointCommit/>`) | The doc step, the own-call rule, and the rules the hook uses to recognize and refuse a commit. |
| `docs/direct/phase_checks.md` (`<PhaseChecks/>`) | Puts rustdoc in `verify.sh doc`, run by the unit director, not in the workers' `lint`. |
| `docs/direct/final_gate_commit.md` (`<FinalGateCommit/>`) | The doc step before the final-gate checkpoint commit. |
| `scripts/direct/test_verify_doc.py` | The doc record for the staged tree, the unchanged index, a failed run, a staged edit during the run, an unstaged edit during the run, `doc=off`, and pruning. |
| `scripts/direct/test_verify_final_targets.py` | `final`'s target selection, a workspace with only a bin, the example refusals before any build, and a failed check stopping before nextest. |
| `scripts/direct/test_verify_untested_examples.py` | The example scan: test attributes, directory examples, `test = true`, refusal order, and that a recorded pass does not hide a new test. |
| `scripts/hooks/test_checkpoint_doc_gate.py` | The hook's recognition (command words, wrappers, quoted arguments, heredoc bodies), path selection, tree, directory, message and fail-closed cases. |

### The `doc` verb

`verify.sh doc [<package>] [--features <list>]` does these steps:

1. It reads the repository root through `git rev-parse --show-toplevel`.
2. It resolves the original target directory from `CARGO_TARGET_DIR` or `cargo metadata` and exports this target for rustdoc.
   It passes the staged tree to `copies.py hold` with `--tree`.
   On natedev, `hold --step doc` runs rustdoc in a numbered copy.
   For a remote machine, `hold --scratch` prints the path of a scratch checkout, and `verify.sh` keeps it open through a file descriptor.
   If the tree is the tree of `HEAD`, both forms of `hold` use that commit.
   Otherwise, they make a private commit of the staged tree in the source repository. This is refused in a numbered copy that `build_copies.py run` holds.
   A step that already runs in a numbered copy and goes to a Linux SSH machine uses `copies.remote_step_source`. That function always makes the private commit.
   Source files and the source index stay unchanged.
3. If `lint.conf` has `doc=off`, it prints one line that says it ignores the switch.
4. It runs `LINT_CONFIG_FORCE=1 invoke_doc --workspace` against the staged snapshot.
   Local execution uses the Cargo token and memory gate.
   The leased copy uses its own Cargo target.
   Remote execution sends the snapshot through `--source-root` with the original repository identity.
   A named package owns feature names without a slash.
   Without a package, feature names pass unchanged.
5. On exit 0, `doc_record` computes the staged tree id again. If the staged tree changed during the run, it prints a notice and writes no record.
6. Otherwise it writes `~/.local/state/verify/doc_pass/<tree_id>.json`.

### Recovery after an incomplete documentation build

After admission, the machine that runs Cargo starts `scripts/lint/doc_index.py`.
This applies to both `verify.sh doc` and `lint doc`.
The helper selects `--target-dir`, then `CARGO_TARGET_DIR`, then the target from `cargo metadata --no-deps`.
With `--target` or `--target=...`, Cargo uses another documentation folder.
The helper starts Cargo directly and skips marks and recovery for these commands.

Each other run locks its own file before it publishes the file as `<target>/doc/.rustdoc-run-<run id>`.
The helper holds the lock until it exits. Cargo does not inherit the lock.
A successful run removes its mark. A failed or stopped run leaves an unlocked mark.

The helper ignores locked marks.
If it finds an unlocked mark, it tries to take the existing Cargo locks and the rustdoc lock on `doc/.lock` without waiting.
It uses `flock` on Linux and a POSIX record lock on macOS for rustdoc.
It checks for unlocked marks again under these locks.
If any remain, it removes `doc/search.index` if present, then removes those unlocked marks.
The helper refuses links at the target, doc folder, and search index.
It releases the repair locks before Cargo starts.
A busy lock or a repair error gives a diagnostic and lets Cargo run.
A damaged index without a mark can cause one failure before the next run repairs it.

The documentation pages stay in place. Cargo documents only changed crates.
Search lists the other crates again only after Cargo documents them again.

### Development features

At call start, `verify.sh` reads `[workspace.metadata.dev] features = [...]` once from the repository root `Cargo.toml`.
It adds this list to check, test, final, doc, and build without `--release`.
This includes filtered test runs.
It merges Work Order `--features` and the build example's required features without duplicates.
A named package owns feature names without a slash. Names with a slash keep their spelling.
Without a package, feature names pass unchanged, including for `doc`.
Release builds and lint receive no dev features.
A missing or empty list keeps the Cargo arguments unchanged.
A value other than a list of strings refuses the step with one line.

The local checkout and target survive exit, including a failed rustdoc run.
Local rustdoc reuses dependencies in the original target directory.
Path-source package ids separate checkout workspace artifacts from worktree artifacts.
Remote rustdoc uses its mirror's build output.
The copies lease prevents concurrent runs from sharing the standing checkout.
No checkout goes in tmpfs.
Rustdoc reads staged sources only, so unstaged and untracked files do not change the result.

The record has four keys.

- `repo_top` gives the resolved repository path where the caller started `verify.sh doc`. This path can name a worktree copy.
- `tree_id` identifies the tree that passed the check.
- `time` gives the UTC time in ISO 8601 format.
- `call_id` gives the build log call ID from `BUILDLOG_CALL_ID`.

The writer saves a temporary file and renames it. It calls `fsync` on the file and the folder. Each write deletes records older than 14 days. The records are outside the worker session folder, so `end_session.sh` does not delete them. Workers can run `doc` too. Their Work Orders do not ask for it.

### The tree id

`doc_tree` copies the real index to a private index in a temporary folder. It then runs `git write-tree` with `GIT_INDEX_FILE` set to that private index. No `git add` runs. The result is git's tree id for the staged index: the tree that a plain `git commit` writes. Unstaged changes and untracked files are not in it. The copy keeps `write-tree` from updating the cache-tree data of the real index, so the real index does not change.

### `lint`

`lint` runs mend, fmt, taplo, and a clippy judgment.
After a failed judgment, it runs fix and fmt passes, then judges again.
[Lint-step fix](build-followups-mul-add.md#lint-step-fix) defines those passes.
Lint does not run rustdoc.
Its form is `verify.sh lint [<package>] [--check] [routing flags]`.
No package means the whole workspace. `--features` and `lint --workspace` refuse with exit 2.

### The hook

The gate catches the commit forms an agent writes in ordinary use. It is not a shell interpreter and does not stop deliberate hiding, such as a commit inside a script file, an alias or a function defined in an earlier call. Where it cannot read a command that holds checkpoint text, it refuses.

The hook gets every Bash call. It decides in this order:

1. If the raw payload has none of `commit`, `merge`, `eval`, `$` or a backquote, it exits before it imports anything.
2. If the tool is not Bash or the command is not a string, it allows the call. A malformed envelope is allowed.
3. It splits the command into shell words and commands with its own parser. Quotes and escapes stay in each word. Comments and heredoc bodies are skipped. A new command starts at `;`, `&`, `&&`, `||`, `|`, `(`, `)`, a line break, `$(` and a backquote. Command positions also follow `then`, `do`, `else`, `elif`, `if`, `while`, `until`, `!`, `{`, closed groups, and case and function bodies. Compound checkpoints count as preceded commands. `time` is also a wrapper. A command inside `$( )` or backquotes counts as an earlier command.
4. In each command, it skips `VAR=value` assignments, redirections, and the wrappers `env`, `command`, `exec`, `sudo`, `nice` and `time` with their options. The next word must be `git` or a path that ends in `/git`. It skips git global options (`-C`, `-c`, `--git-dir`, `--work-tree`, `--no-pager` and others) up to the subcommand. Only `commit` and `merge` count. A word in the argument of another program, such as `echo`, is never a commit. If no command is a git commit or merge, it allows the call. The change-review parser is not loaded before this point, so a broken parser cannot refuse calls that do not commit.
5. Conditions (`if`/`then`/`elif`/`else`/`fi`), `while`/`until` loops, ordinary `for … in …; do … done` loops, case arms, groups, `!`, `time` and function bodies are modeled. Only command words inside them count: quoted example text is never checkpoint evidence. Opaque commands are `eval`, expanded command words, `sh`/`bash`/`zsh -c`, unmodeled `env` options, `coproc`, `select`, `[[ ]]`, `(( ))` and arithmetic `for`. Their own quote-removed words trigger refusal in every repo when they hold both `checkpoint(` and `git` with `commit` or `merge`: the target is unknown. Without checkpoint text, those git words trigger refusal only in a Cargo cwd. Unrelated opaque calls such as `$EDITOR file` and `eval "$(direnv hook zsh)"` pass. Text in another command never supplies fallback evidence. `env -C <dir>` and `env --chdir=<dir>` resolve the target directory before git's own `-C`; an unresolvable directory is unreadable.
6. For a commit, it reads literal `-m` text, `-F` files, reused subjects (`--amend`, `-C`, `-c`), and `MERGE_MSG` or `SQUASH_MSG`. A readable message is a checkpoint when a line matches `SUBJECT`; unreadable messages count only in Cargo repos. A merge with no message option uses git's ordinary default subject in every repo; `--log` does not supply a message. A literal merge message follows the checkpoint rules in every repo, including the own-call rule. A merge with `-e`/`--edit` or an unreadable `-F` message counts only in a Cargo repo. `--fixup` and `--squash` before `--` are not checkpoints. Commit and merge share a short-option parser: flags in a cluster are read in order until a value-taking letter consumes its attached remainder or the next word. `-S` and commit `-u` take optional attached values only. Thus `-amtext` means `-a` plus message `text`, and letters inside that message never become flags. Unknown short letters make the invocation unreadable under the same scope rules. Parsing options stops at `--`: later words are paths, even when named `--fixup` or `--squash`, and never bypass the tree or record check.
7. For a checkpoint, it refuses these calls in every repo:
   - `--git-dir` or `--work-tree`, or a `GIT_DIR=`, `GIT_INDEX_FILE=` or `GIT_WORK_TREE=` assignment before `git`.
   - Any command before the commit in the same call, on an earlier line, or inside `$( )`.
   - A `git -C` directory it cannot resolve: a shell expansion, an unquoted glob, or a quoted or attached tilde.
8. It resolves the repo top. If the top has no `Cargo.toml`, it allows the commit. Outside git, it allows the commit unless the requested folder has a `Cargo.toml`.
9. In a Cargo repo, it refuses a checkpoint merge, because the merge tree does not exist yet. The merge must finish first; then `doc` judges its staged tree and a commit writes the checkpoint.
10. Paths and selection options must be literal: no shell expansion, unquoted glob or brace, and no leading `~`. It refuses `-p`, `--patch`, `--interactive` and `--pathspec*`, because their tree is not known before the commit runs. It refuses `--only` with `--include`, `-a` with paths, `--only` or `--include`, and `--only` or `--include` without paths (except `--only --amend`).
11. It computes the commit's tree with a private index:
    - No selection: the index as it is.
    - `-a`: the index plus `git add -u` (tracked changes and deletions only).
    - `--only`, `-o` or paths: `HEAD` plus `git add` of the paths.
    - `--include` or `-i`: the index plus `git add` of the paths.
    - `--only --amend` with no paths: the tree of `HEAD`.
12. It loads `doc_pass/<tree>.json`. The record must exist and be a JSON object. Its `tree_id` must match the tree that Git will commit. `time` and `call_id` must be strings. The hook ignores `repo_top`, so a pass from a copy applies to the same tree.

A refusal is a `permissionDecision: deny` with a reason. The reason names the cause and the fix: run `verify.sh doc` as the last command before the commit, run the checkpoint as the first command of its own Bash call, use a literal directory, path or git command, or write a literal subject. Any error while it parses a call that passed step 1, or while it checks a Cargo checkpoint, refuses the call: the gate fails closed.

### `final`

An unpinned `verify.sh final [<package>]` runs the workspace all-targets check, then nextest with `--tests`.
Both steps run on natedev.
A target flag pins both movable steps to that target.
A pinned final keeps the clean-tree check and saves no pass.
The check type-checks every example once.
A named package limits nextest to that package. The check still covers the whole workspace.
`--tests` selects each target with `test = true`.
By default, this includes libraries, binaries, and integration tests, but no examples.
`final` does not pass `--lib`, so a workspace without a library works.

Without `--saved`, `final` always runs these commands, even when a prior pass exists.
A run with a named package or an explicit routing flag saves no pass.
On exit 0, an unpinned workspace run saves a pass only if the checkout stays clean with the same Git tree.
Staged changes, unstaged changes, and untracked files prevent a record.
A failed run or changed tree prints one line and writes no record.

The machine-wide record is `~/.local/state/verify/final_pass/<tree>.json`.
`VERIFY_STATE_DIR` changes the `verify` folder for private state. The record
has `tree`, `head`, `repo` (origin URL, or repo top when there is no origin),
`rustc` (`rustc -vV`), `verify_sha256`, `features` (the merged dev feature
list passed to Cargo), `host`, `status` (0) and `at` (UTC ISO time). The file
and folder are synced after an atomic write. Writes prune JSON records older
than 14 days. The record survives session cleanup and can be reused from a
second checkout of the same tree.

`verify.sh final --saved [--tree <tree>]` reads this proof.
Without `--tree`, it requires the current clean HEAD tree.
It prints the JSON record and exits 0 only when the tree, status, compiler text, and `verify.sh` hash match.
A missing, unreadable, or different record exits 1 with one reason.
This query runs before environment setup. It uses no Cargo or build admission and needs no unit session.
It never writes state or prunes records. `--tree` requires `--saved`.

### The example scan

`verify_metadata.py` answers `untested-examples:<scope>` from the call's saved metadata before the cache lookup and any build.
It runs for `final` and `verify.sh test [<package>[,<package>...]]`, with or without `--features`.
It does not run for `--filter` or `--test <name>`.
For each example, it scans for source lines that start with `#[cfg(test)]` or `#[...test]`, with optional `path::` segments.
For a directory example (`examples/<name>/main.rs`), it scans every `.rs` file in that folder.
A commented attribute does not match.
Each violation gets two stderr lines, a reason and a correction:

- `example <name> holds a test: <path>:<line> has <attribute>, and examples carry no tests.` / `move it into <package>'s src/ or tests/, or delete it.`
- `example <name> sets test = true in <manifest>, and examples carry no tests.` / `remove test = true from its [[example]] entry.`

One example can get both refusals; the test refusal comes first. Offenders follow metadata order: package, then target. A blank line separates two offenders. Any offender gives exit 2.

`verify_metadata.py` selects targets with `test-targets` for `verify.sh test [<package>[,<package>...]]`.
For a package list, verify combines the target flags for all named packages and removes duplicates.
`take_test_targets` reads the flags into `TEST_SELECTION`.
Without a package, it reads every workspace member.
For a named package, it selects `--lib` when present, binaries, and test-enabled `test` and `bench` targets.
It never selects examples.
If required features are off, or another member shares a target's kind and name, it uses `--bins --tests`.
It also adds `--lib` when the package has a library.

## Invariants

- `verify.sh doc` cannot be switched off. It sets `LINT_CONFIG_FORCE=1`, and `lint.conf` `doc=off` only prints a notice.
- `doc` always covers the whole workspace. A change in one member can break the intra-doc links of another member.
- `verify.sh` and the hook use the same record path, `~/.local/state/verify/doc_pass/<tree_id>.json`.
- `doc_tree` writes the staged tree from a private copy of the index. It runs no `git add` and never changes the real index. Unstaged and untracked files are not in the tree.
- `doc` prepares its staged snapshot through `copies.py hold`.
  Local rustdoc runs in a numbered copy and uses the Cargo target of that copy.
  Remote rustdoc copies a scratch checkout to its mirror and uses the mirror's build output.
  The record gives the caller's repository path for information only.
  The numbered copy stays for later reuse. The scratch checkout lasts until the step ends.
- A staged tree that changes during a `doc` run writes no record. An unstaged edit during the run does not stop the record. A failed `doc` writes no record.
- `lint` does not run rustdoc and refuses `--features`.
- The hook fails closed for Cargo checkpoints and opaque commands with git commit/merge words plus explicit checkpoint text in any cwd (or unreadable messages in a Cargo cwd). Modeled constructs never use quote-removed fallback evidence. Unrelated opaque calls and default merges pass. The first check stays cheap: every Bash call reaches it.
- Only a `git` command word starts a commit or merge. Text in the argument of another program, a comment or a heredoc body is never a commit.
- Every checkpoint in a Cargo repo needs a record for exactly the tree that its options write.
- Both hooks use the command parser in `checkpoint_gate.py`. The doc hook uses `SUBJECT` to check each message line.
- `final` must not link examples, and the example scan must run before any build. Together they make sure no test is lost.
- `final` must not pass `--lib`.
- `verify_doc_test_support.py` sets `LINT_SKIP_SWEEP=1` in the doc-test environment.
  This prevents a detached lint sweep from writing into the temporary home after the test ends.
- Tests that pin this: `test_verify_doc.py`, the `test_verify_lint_*.py` modules (shared fixture: `verify_lint_scope_test_support.py`), `test_checkpoint_doc_gate.py`, `test_verify_final_targets.py` and `test_verify_untested_examples.py`.
- A repo with no `Cargo.toml`, such as `~/.claude`, needs no doc record, but its checkpoints still follow the own-call rule.

## Calibration / gotchas

- In every repo, the checkpoint commit is the first command in its own Bash call. An earlier command can change the folder or the index. Put `cd`, `git add` and `verify.sh doc` in earlier calls. Commands after the commit, such as a push, are allowed. A line break also ends a command, so a command on an earlier line is an earlier command.
- Only the commit's own message makes it a checkpoint. Checkpoint text in an `echo`, in another command's quoted argument, or in a heredoc that writes a file does not make a commit.
- A shell expansion in a commit message, `$'…'` included, makes the message unreadable. In a Cargo repo an unreadable message counts as a checkpoint. Use literal `-m` text, a `-F` file, or the `"$(cat <<'EOF' … EOF)"` heredoc form. The shared reader reads this form and one quoted stdin heredoc without shell execution.
- A merge with no message option uses git's default subject, except `merge --continue`, which reads `MERGE_MSG`. Literal checkpoint merge messages follow the own-call rule in every repo. A Cargo checkpoint merge must finish with `--no-commit`; then run `doc` and commit the staged tree with the checkpoint subject.
- Opaque explicit checkpoint commands are refused even from a non-Cargo cwd: `eval 'git -C <cargo repo> commit -m "checkpoint(x): p"'` cannot establish its target. Without checkpoint text, opaque git commit/merge words refuse only in a Cargo cwd. Modeled conditions, loops, groups, case arms and function bodies inspect command words, so quoted examples inside them pass.
- Both hooks ignore example checkpoint text in other commands. Both hooks pass help requests before repository and message checks.
- Both hooks refuse `--trailer` on checkpoints and merges, or when the message or merge state is unknown. Supply the complete message through literal `-m` text, a `-F` file, or a supported heredoc.
- `doc` judges only the staged tree. A plain `git commit` also leaves out unstaged and untracked files, so they need no action. With `-a`, `--only`, `--include` or paths, the commit writes working changes that `doc` did not judge. The record then matches only if those changes were staged before `doc`.
- Local `doc` runs in a numbered copy from `copies.py hold` and uses the Cargo target of that copy.
  The lease of the copy covers the build step. A wait for memory holds no copy and no lease.
  `StagedSource` preserves unchanged source mtimes.
  The copies owner repairs the private index and removes stale private index locks under that lease.
- A local doc step can wait for memory even when rustdoc itself needs little time.
- An example that sets `test = true` makes an unfiltered `test` or `final` refuse. Whitespace around `=` does not change this rule.
- A hana build outside its checkout needs its flake shell (`direnv exec <hana checkout> …`).
  Without it, mold can fail with `library not found: gbm`.

## Why

One rustdoc run at the checkpoint checks the exact committed tree without repeating rustdoc in worker lint calls.
The shared hook covers Cargo repositories without installing a Git hook in each repository.
Whole-workspace rustdoc checks links between members.

The all-targets check already type-checks examples.
Nextest uses `--tests` to avoid linking those examples again.
The example scan prevents this selection from losing an example test.
`--lib --bins --tests` cannot replace it, because `--lib` fails in a workspace with no library.
