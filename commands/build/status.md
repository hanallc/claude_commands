---
description: Show build target status.
---

Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_targets/build_targets.py status` and show its lines unchanged. `$ARGUMENTS` accepts only `--probe`: add it to run `~/.claude/scripts/lib/py ~/.claude/scripts/build_targets/build_targets.py status --probe`. Without it, this command only reads coordination state and, on natedev, the live build queue. `/build:mac status` instead settles block state and can change it.

Use `/build:page` for waiting steps, their wait reasons, and running steps' promised and measured memory.

The first line is `MAC IDLE` when no natedev build or test runs on the Mac for the configured alert interval (default 3 minutes) while eligible steps wait. It is bold red in a terminal and plain when piped. The holder clears a block with `/build:mac unblock`. For an idle claim, resume build or test work or release it so waiting steps can take the Mac. For a free Mac, the build-queue-alerts duty holder checks why waiting steps do not take it. The line clears when work starts or no eligible steps wait. `MAC UNREACHABLE` appears immediately for a connection outage; restore access. `MAC IDLE WATCH` names unreadable state or a reading past its configured freshness limit (default 5 minutes); repair the named state or check `buildlog-sample.timer`. This line reads the saved result and local timing config.

- `free`: start work through its normal gate. The natedev line shows `free` only when the build queue has no live run there and no run waits for it.
- `natedev: running <step> (<repository>, unit <name>) since <time>; <n> runs wait`: one run of the build queue works on natedev.
  With more runs, the line shows `<n> runs at work, the oldest is <step> (...) since <time>`. With none, it shows `no run at work; <n> runs wait`. `no run at work` alone means that a run is between two steps.
  A start on an earlier day shows its date.
  The line leaves out a repository or a unit that the queue does not know, and the count when no run waits.
  Start work through its normal gate; the queue gives it a place.
- `natedev: the queue did not answer`: the work on natedev is unknown. Do not read it as `free`. Run the command again.
- `natedev: the queue is on natedev; read it there`: this line is normal on the Mac, because only natedev has the queue. Run the command on natedev.
- `kept for cleanup: <owner> <what> since <time>`: a claim whose owner ended keeps its Mac place for cleanup. It holds no work and has no timer. Confirm that the remote work ended, then release it as for `running`.
- `running` on another target: let the named job finish. The Mac lists each repository claim with its job and start time. `/build:mac status` shows remote work that remains after its owner exits. Confirm that the remote work ended. Read the identity fields from the claim record. Run `~/.claude/scripts/lib/py ~/.claude/scripts/mac_test/mac_test.py release --pid <pid> --claim-id <claim_id> --episode <episode> --attempt <attempt>`.
  Claims and holds with a known holder session add ` (showrunner <name>, unit <name>)` after `since <time>`. Missing relationships show `—`; an unknown holder or failed lookup keeps the original line.
- `held`: wait for the named holder or release your own with `/build:hold release`. The holder or a producer can end a Mac block with `/build:mac unblock`.
  A producer from another production must ask the holder's producer and give the answer with `--words`.
  If CI stays off after release, run `github-warmup`.
  A natedev hold ends by itself at its release time. If its enforcer does not run, it shows `release overdue since HH:MM <zone>`.
- `unreachable`: run `/build:status --probe` to check the connection, then restore access before retrying Mac work.
- `state unreadable`: inspect the named path. For a natedev record, use `/build:hold release`.
  It removes your holder file and sets a damaged release record aside.
  Check a damaged Mac claim's holder and running job before repairing its file.
  Use `/build:mac block <why> hours N` or `/build:mac unblock` for a Mac block.
  Release a readable claim with `mac_test.py release --pid <pid> --claim-id <claim_id> --episode <episode> --attempt <attempt>`.
