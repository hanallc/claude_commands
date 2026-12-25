---
description: Clear, drain, or release builds by target.
---

`$ARGUMENTS` accepts `clear [target] <why>`, `drain [target] <why>`, `release [target]`, `quiet`, or `status`.
The shared `config/build_targets.conf` sets `default_target=natedev`.
Use `natedev`, `mac`, or `mac-linux`, as listed in the target configuration.
An unknown target returns exit 2 and lists the valid names.
Use `/build:mac block <why> hours N` and `/build:mac unblock` for a Mac maintenance block.
Take a hold only when Nate requests it.
Quote Nate's words in the reason for `--for`.
The hold command does not verify those words.

## Clear existing work

Only nate can order a clear, including a renewal.
Agents must give his exact words with `--words`, the tab with `--tab`, and the time with `--time`.
Use `HH:MM` or `YYYY-MM-DDTHH:MM` in the zone of `--zone`.
A time without a date means the most recent occurrence.
The command refuses a future date and time.
A user terminal needs no quote. An unproved caller needs all three values.
The command cannot prove that the words are real.
A repeated clear sets a new start time.
Each clear notifies the producer of the member with the `BUILD_QUEUE_ALERTS` duty.
A delivery failure leaves the clear in force.

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_hold/build_hold.py clear [target] --words '<quote>' --tab '<tab>' --time HH:MM --for '<why>' --release-eta HH:MM --zone <IANA zone>`.
2. Add `--keep <pid>` for each run that must continue.
3. Use `YYYY-MM-DDTHH:MM` instead of `HH:MM` for a later date.
4. Send the printed notice with `/notify_top_level --here`.

Your fixed staff ID owns the hold.
Repeated calls add checked PID and start-time pairs to the same keep list.
The command stops existing queued gates and running work outside the allow rules.
It keeps the sole holder's work, explicit keep entries and their children, user terminal work, and shared sccache work.
On natedev, live Mac or AWS claims keep their runs.
On an SSH target, clear stops the work that holds the launch on that target.
A Mac step that `verify.sh` runs through `offload.py` stops alone. The enforcer sends TERM to the local step runner and confirms that the runner exited.
The run and its steps on natedev and AWS go on. The stopped step waits for the release and then runs again.
On `mac-linux`, the gate process holds the launch, so clear stops the whole gate. A direct `offload.py` call also stops as a whole.
A run that stops as a whole gets the restart notice, as on natedev.
A runner that ignores TERM gets one KILL after the cleanup wait (`TERM_GRACE_SECONDS` plus `leftover_timeout_s` in `mac_test.conf`).
A queued step for that target needs no stop: it waits for the release.
Unreadable work records delay enforcement.
The release notifies stopped sessions.
New work for the named target waits until release.
CI work that the service cannot stop continues if already admitted.
Other CI requests stay queued until release.

## Drain existing work

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_hold/build_hold.py drain [target] --for '<why>' --release-eta HH:MM --zone <IANA zone>`.
2. Add `--keep <pid>` for an additional run that must continue.
3. Use `YYYY-MM-DDTHH:MM` instead of `HH:MM` for a later date.

A drain that starts a hold discovers the runs to keep.
On natedev, it keeps CI workers, builds that the enforcer could stop, and outermost gates that hold work.
A gate holds work when it has a cargo child, an admission reservation, a live Mac or AWS claim, or a remote waiter.
On an SSH target, it keeps runs that started a step there.
On the Mac and its Linux guest, a saved launch permission identifies a started run even between steps.
A direct claim keeps its owner's run.
Every `verify.sh` call and step of a kept run finishes. A step with no recorded run keeps its outermost gate or its runner.
The first drain publishes the hold and repeats discovery before it starts the enforcer.
The second discovery adds only processes that started before the publication bound.
A release during the second discovery ends the command without restoring the hold.
If the first drain stops before it prints its `is draining` line, release the hold and drain again.
A drain by a holder that already has a hold on the target, also a clear hold, is a renewal.
A renewal does no discovery. It keeps the runs that the hold already keeps and each `--keep`.
A run that started during the hold waits for the release, unless `--keep` names it.
Kept runs finish.
A gate that only waits in the queue is not kept: it waits for the release like new work.
New work for the named target waits until release.
Each 60 seconds, the command prints `draining: N runs remain`.
Completion prints `drained; <target> stays held until release` and returns 0.
Ctrl-C returns 130 and retains the hold.

## Status and release

The holder, a producer, or nate at a user terminal can end the hold.
`--holder` selects the hold. The command checks the caller's staff ID separately.
A worker has its own staff ID.
A producer can release a hold in its own production without an answer.
For another production, ask the holder's producer first.
Give the answer with `--words '<answer>'`.
Ask the holder directly if the holder is a producer.
The command also requires an answer when it cannot find the producer.
The command cannot prove that the words are real.
When someone else ends the hold, the command tells the holder and its producer. It skips the caller.

1. Run `/build:status` to inspect the holds by target.
2. Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_hold/build_hold.py quiet` before a test that needs quiet builds.
3. Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_hold/build_hold.py release [target]` when the work ends.

Status derives `draining (N runs left)` or `held` from live keep entries.
It names each queued or running CI job and the time that state began.
Clear and drain require a future release time in the named zone.
The limit on natedev, mac and mac-linux is 2 hours from the command.
This time includes the time that started runs need to finish.
At that time, the hold ends by itself and the enforcer sends the holder one message.
To end the hold earlier, release it.
To renew without a gap, repeat the same command before the hold ends.
Give a new end time at most 2 hours from the renewal.
"Drain existing work" gives the runs that a drain renewal keeps.
`quiet` waits up to ten minutes for every user's cargo and compiler processes to end.
Load alone does not delay it.
Exit 1 names remaining builds by user.
Success prints the load and the five processes with the highest current CPU use.
Use a detached run for this wait.

Release removes the caller's holder file before recording delivery state.
Another holder keeps the target held.
The enforcer exits after the last holder file disappears.
Release skips a recipient when it confirms that both the staff row and the session are absent.
Release lists a missing session with a staff row under `Not reached`.
The sender skips closed Codex workers with no route. Their next assignment resumes them.
On `No hold cycle: broadcast this release to every session.`, use `/notify_top_level --here`.
On `Not reached, tell them yourself: ...`, tell each named session.
`release --resume` completes pending notices only when no holder file remains.

## Build calls and recovery

Before raw cargo, run `build_hold.py wait`.
Exit 0 permits the build.
Exit 10 refuses it and records a known session for release notice.
Exit 12 means the state cannot be read.
Start builds only after exit 0.
The existing Bash guard uses the same hold and caller check.
Eligible `verify.sh` test steps can use the Mac while natedev remains held.

Inspect any path named by `state unreadable`.
Use `release <target>` to remove your holder record.
`/build:hold release` sets a damaged release record aside.
For a damaged Mac claim, check its holder and running job before repairing the file.
Use `/build:mac block <why> hours N` or `/build:mac unblock` for a Mac block.

Installed scripts refuse hold-directory overrides and a changed `HOME`.
Unset the override and use a shell with the user's writable `HOME`.
