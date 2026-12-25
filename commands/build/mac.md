---
description: Hold the Mac, audit packages, or run a queued Mac command.
---

`$ARGUMENTS` is `block <why> hours N`, `unblock`, `status`, or `audit <repo dir>`.

Run `block` only on nate's explicit request for a Mac hold.
A go from nate for a Mac run means a normal queued run, not a hold.
Source: nate, in a producer session, 2026-11-23 about 12:14 PST: "yes a hold has to be explicitly requested by me - but i don't know how you are making that be invariant".

Quote nate's words in the reason for `--for`.
The command does not verify his words.

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py block --holder '<your session name>' --for '<why>' --hours N`.
   A unit director also passes `--showrunner '<showrunner name>'`.
   Resolve the name with `~/.claude/scripts/lib/py ~/.claude/scripts/production/showrunners.py name <showrunner name>`.
   A run that already started on the Mac or its Linux guest finishes all its steps.
   New work waits, except for the holder's own work.
   Only on nate’s order, use `/build:hold clear mac` to stop Mac steps that the queue started.
   Only on nate’s order, use `/build:hold clear mac-linux` to stop guest gates that the queue started.
   It disables CI's Mac switch while pending or active.
   The block waits for existing CI Mac jobs.
   The free message arrives when that work ends.
   New CI runs skip macOS and remain green.
   Repeat the listed CI commits after release.
   Give a positive duration of at most 2 hours, including the time that started runs need to finish.
   Repeat `block` with `--hours N` before the block ends to renew it without a gap.
2. Run `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py unblock --holder '<your session name>'` to end your block.
   Unblock and expiry open the Mac for queue work even if Hana CI stays off.
   The watcher retries every 60 minutes and notifies the holder and showrunner until CI can use the Mac again.
   A new block takes responsibility for the retry when it ends.
   The command leaves a switch off if someone else disabled it before the block.
3. `status` runs `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py status`. It settles block state and may lift an expired block, restore CI, or send pending messages. For a read-only view, use `/build:status`.
4. `audit <repo dir>` runs `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/audit.py <repo dir>`. Its table shows compile-time gating: a gated test is not built on the Mac. `Not built on the Mac` names omitted lines.

Run `block`, `unblock`, and `status` with the sandbox off; they write state, call `gh`, and start the block watcher.

Only nate can order a clear of running work on the Mac or its guest.
Give `--words '<quote>' --tab '<tab>' --time HH:MM` with each clear. Use the zone of `--zone`.

The holder, a producer, or nate at a user terminal can end the block.
`--holder` selects the block. The command checks the caller's staff ID separately.
A worker has its own staff ID.
A producer can release a hold in its own production without an answer.
For another production, ask the holder's producer first.
Give the answer with `--words '<answer>'`.
Ask the holder directly if the holder is a producer.
The command also requires an answer when it cannot find the producer.
The command cannot prove that the words are real.
When someone else ends the hold, the command tells the holder and its producer. It skips the caller.

## State and recovery

- `free` with no block: start work through its normal claim. `running`: let the job finish; do not remove a live job's claim.
- A kept claim means the claiming process died, but its remote work can remain. `status` shows the host, time, and PID. Confirm that the remote work ended. Read `claim_id`, `episode`, and `attempt` from the claim record. Run `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py release --pid <pid> --claim-id <claim_id> --episode <episode> --attempt <attempt>`. The offload runner ends remote work before it releases a claim that it takes over.
- For `blocked` or `block pending`, wait for release or the free message.
- If CI can still use the Mac, run `github-warmup` and repeat `block` with `--hours N`.
- If CI stays off after release, run `github-warmup`. The watcher retries automatically.
- `unreachable`: use `/build:status --probe`; restore the connection before remote work.
- `state unreadable`: inspect the named `~/.local/state/mac-test/block.json`, `run.json`, or `claims/<repo>.json`. Check the holder and any running job before you repair or remove a damaged file. Repeat `block` or `unblock` for a block. Release a readable kept claim with `release --pid <pid> --claim-id <claim_id> --episode <episode> --attempt <attempt>`. Use `/build:hold` for a natedev holder or release record.

## Run a command from natedev

Use `mac_queue_run.py` or a queued build route for Mac work from natedev.
The runner takes a queue placement and sends `MAC_PLACEMENT` with the command over SSH.
The Mac cargo gate requires a live placement for agent and SSH calls. A separate Mac claim gives no permission to run.
The runner returns the placement after the command ends or a signal stops it.
`mac_run.sh` uses one placement for its builds and launch.
The user's own Mac terminal needs no placement. The detector reports each unplaced build to builds, also a build that launchd or tmux started.

1. Build Hana for a shot in the fixed Mac checkout. Ask your producer for a Mac permission first (`allow-machine`); else the queue can place the run on another machine:

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/hand_made.py --why 'Build Hana for a camera shot' --repo ~/rust/hana -- cargo build -p hana
   ```

2. Install cargo-liner:

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_queue_run.py --what 'Install cargo-liner' --kind install --package cargo-liner -- /bin/zsh -c 'cargo install cargo-liner --locked'
   ```

3. Run a probe in an existing scratch folder:

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_queue_run.py --what 'Check the Mac compiler' --kind probe --package rustc --cwd /Users/natemccoy/.cache/claude/scratch/mac-probe -- /bin/zsh -c 'rustc --version'
   ```

Use the checkout service to create the scratch folder before the probe.
Do not run these commands through plain SSH.
A hand Mac command needs a producer, or a producer's permission for the Mac (`allow-machine`, List 2602).
A run of any other staff member waits for the producer's answer. A caller with no staff row gets a refusal.
Read the named placement and reason when the cargo gate refuses a command.
`no answer in <n>s` and `placement check failed with status 255` name a failed link to natedev, not a fault of the command. Run the command again.
`admission service unavailable` names a failed link only with `no socket`, `connect refused` or `build queue unreachable`. Then run the command again.
Each other text of `placement check failed` is a refusal. Read its reason.
