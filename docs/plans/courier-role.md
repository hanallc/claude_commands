# Plan: the Courier role in the staff tools (List 6211, part 3)

> **Status: plan for review.** No code, hook, route or config key changed.
> **Source:** step 2 of `~/rust/hanadocs/iris/messaging-prototype-plan.md` (lines 128–155) and the table “Work in ~/.claude” of `~/rust/hanadocs/showrunners/cliff/mercury/messaging-plan.md`.
> **Line numbers** refer to `~/.claude` main at `3e2d511956`. Paths start in `scripts/`.

## Recommendation

Keep `hermes` and `mercury` as units. Add two duties, and let each duty lock the family of its holder. Add no staff kind and no unit type.

- A duty is already unique, survives a rename, and blocks the retirement of its holder.
- An old copy of the staff tools keeps a duty name that it does not know. It stops on a kind or a unit type that it does not know (`agents/staff_record.py:167-170`).
- No reader can show a Courier as a freestanding session, because its row stays a unit.

This differs from the design in one point. The design keeps a family lock as its own fact on the staff record. Here the duty is the lock, so the two can never disagree. The lock starts and ends with the duty. iris confirmed this point on December 24: the duty is the lock, and there is no second lock field.

## Problems to solve first

| # | Problem | Evidence | Proposal | Who decides |
| --- | --- | --- | --- | --- |
| 1 | The crate reads `owner_generation` as the ownership generation. No live row has it. | All 426 live rows had none at 17:13 +07 on December 24. A live row holds it only during a profile switch (`production/staff.py:747`), and `end_live_switch` (4793) removes it. | Add a separate row field, `delivery_generation`, for the holder of a delivery duty. The crate reads that field for a Courier. For a recipient, the crate compares the staff ID and the current session, and an absent `owner_generation` is not an error. | Decided. cliff accepted the field on December 24: a top-level JSON integer of 1 or more on each holder. The crate refuses text and has no default. The crate does not read `owner_generation`. |
| 2 | `mercury` runs on Claude now. The design refuses a holder of the wrong family, so `codex-delivery` cannot go active. | Its account home is a Claude home. | Keep the Codex route off until nate moves `mercury` to Codex. | nate: only nate moves a unit between families |
| 3 | The tools refuse a unit on Codex. | `_refuse_codex_production`, `agents/set_model.py:603-606`: “units and showrunners start only on Claude until the pilot ends”. | Permit it for the holder of `codex-delivery` only, after nate ends the pilot or approves this exception. | nate |
| 4 | `cliff` is a production that ends. Its units retire with it, but the Couriers are permanent. | The parent of both units is `cliff`. | Move both units to a permanent showrunner before activation. `linus` is the proposal, because `postmaster` works there. | nate. iris asks him with the first assignment. Phase 6 must work with each parent. |

## The two duties

| Duty | Family | First holder | Who can hold it |
| --- | --- | --- | --- |
| `claude-delivery` | Claude | `hermes` | An active unit whose family is Claude |
| `codex-delivery` | Codex | `mercury` | An active unit whose family is Codex |

Changes in `production/staff.py`:

1. Add `CLAUDE_DELIVERY` and `CODEX_DELIVERY` to `Duty` (66-101).
2. Add one map, `DELIVERY_FAMILY`, from each delivery duty to its family. Each check below reads this map.
3. `can_take_duty` (7075) accepts only a unit of the correct family for a delivery duty. It reads the family with `member_family` (`lib/models_registry.py:1090`). The answer `assigned` is not a proof and is refused.
4. `move_duty` (7081) needs no check for one member with both duties. The family check covers it.
5. Add `delivery_generation` to the row. Only the staff authority writes it, in the same transaction as the change.

The generation grows by one when one of these changes: the holder, the current session, the family, the account home, the machine, or the exited state. A rename, a new parent and a pause do not change it. On a duty move, the new holder gets the generation of the old holder plus one. So a generation is never used two times.

The crate reads the staff record through its own index. After each write of the staff record, the staff authority runs `cargo-courier staff-index build`. Without this run, the crate answers “stale index”. The command comes with phase 3 of hermes, so it is a part of phase 3 here and not of phase 1.

From phase 5.5 of hermes, the index build refuses a staff record with an unknown schema value, and the old index stays. A change of the schema in `staff.json` therefore needs a new cargo-courier first. Tell linus before such a change (cliff, December 25).

nate approves the first assignment of each duty. The rule is in `docs/as-built/roles-and-names.md:47`: no change to a live duty before the user approves it.

## The family lock

The lock is one check, `require_delivery_family(row, family)`, at each place that can change the family. The staff authority is the last guard, so a missed caller cannot break the lock.

| Place | File and line | Result for a holder |
| --- | --- | --- |
| The publication of a new owner after a switch | `production/staff.py:4839` `publish_switch_owner` | Refuse another family. This is the last guard. |
| The publication of an owner | `production/staff.py:5110` `publish_owner` | Refuse another family |
| A changed session with a new account home | `production/staff.py:5181` `update_current_session` | Refuse a home of another family |
| A model change for one member | `agents/set_model.py:988-993` | Refuse in the preview, before a stop |
| A model change for a whole role | `agents/set_model.py:1133-1170` | Leave the holder out when the family changes, and name it in the result. The other units move. |
| An account change for a whole role | `agents/set_model.py:1558-1565` | Already skips a member of another family |

A change of model or effort inside the family stays possible. The account selection stays as it is: `hermes` follows the group of the unit directors (`accounts/moves.py:97`), and `mercury` follows the `workers` account (`accounts/role_map.py:38`).

The fence of a program change reads the duty in the same staff transaction. A refused change sets no fence.

An account pin is not a lock. It ends when the group moves.

### Conditions before the first unit gets a duty

morty set these conditions in the check of phase 2 (December 24). Phase 3 completes them. The exit test in phase 5 proves them.

1. **Each program that can change the family has the early check.** Name each one and add a test: `agents set-model` for one member and for a role, the group moves and the account moves (List 1716), `agents restart`, `agents reboot` and the restart after a crash. Where only the last staff write refuses, the session of the holder is already stopped, and no unit delivers the urgent mail.
2. **A holder that is left out of a role change starts again on its own model.** A resume already asks for the program of the conversation (`agents/member_launch.py:433`). If the role has no model for that program, the resume uses the saved model and effort of the conversation. Two starts do not have this protection: a new conversation, which uses the default of the role, and the resume at `herdr/herdr_sessions.py:161`, which always asks for Claude. Both must ask for the family of the duty.
3. **An unknown family is refused.** `can_take_duty` refuses it now, but `delivery_locks` accepts it as the new family. Both must refuse it. The staff authority must refuse only the change from a known family to an unknown one, so that an old fault does not stop other writes.
4. **An unknown `mailbox` value gives a notice.** `session_send` refuses each send to that row, and now only the sender sees it. Before a program writes the field, the refusal must also reach the holder of `message-owner-notices`.

## Checks for each action

“Proof” means these five facts, read together from the staff authority: one holder, correct family, current session, live process, current generation.

| Action | Today | Change |
| --- | --- | --- |
| **Account move** | `accounts/moves.py` and `agents/stop_resume.py` stop the session and resume it on the new account. | 1. Stop new claims: publish the new generation before the stop. 2. Move. 3. The plugin starts the listener of the session. 4. Make the proof. A failure keeps the route off and tells the holder of `message-owner-notices`. Never move both Couriers at the same time. |
| **Rename** | `staff.rename` (6479) keeps the ID, the duties and the old name. | No code change. One test proves that the duty, the generation and the mailbox stay. Callers use the duty or the staff ID, never the name. |
| **New parent** | `production/staff_move.py:48` changes only the parent. | No code change. One test. |
| **Pause of one unit** | `agents pause` sets the pause and stops the workers of the unit. The session stays. | The pause stops the unit work. It does not stop the delivery duty, because urgent mail must arrive during a pause. The listener keeps running and starts no model turn. |
| **Pause of a production** | `agents/shutdown.py:904` handles each row. | The same rule. |
| **Exit** | `agents/shutdown.py:1017-1057` stops the session. The row keeps its duty, and `duty_holder` (1647) still returns it. | Refuse nothing (iris, December 24). The command prints one line: urgent mail for the family waits until the unit runs again or the duty moves. The case “Lost session” applies. |
| **Restart of one member** | `agents/restart.py:3072` can keep or change the session ID. | The endpoint belongs to the session, and `listen` does not read the staff record (cliff, December 25). The generation stays when the session ID stays. The old `listen` can live for a short time after its Claude ends and holds the folder of the session. The new one then ends with an error, and the plugin starts it again after a short wait. After a new session ID, the plugin ends the old `listen` first. Make the proof after the start. |
| **Restart of all, reboot** | `agents/restart.py:3097`, `agents/reboot.py:317` | Start the two Couriers first. Make the proof before other sessions start. Mail that arrives earlier stays in the mailbox. |
| **Retirement** | `hand_over_retirement_duties` checks each recipient before the first move. `--duty-to` accepts `STAFF` for all duties and `DUTY=STAFF` for one duty. The authority refuses the loss of a duty. | Done in phase 3. |
| **Lost session** | No check. The next send finds no endpoint. | The send reports the failure or keeps the mail. It never selects another member by name. The registered repair unit makes the proof and sends one notice. |

A duty move uses this order:

1. Stop new claims for the old holder. Publish the higher generation with no active holder.
2. Resolve each uncertain attempt against its original conversation. The crate does this with `review` and `status`.
3. Publish the new holder.
4. Make the proof. The listener serves the session, so a move to a session with a listener starts nothing.
5. Turn the route on again.

If step 3 or 4 fails, the route stays off and the mail stays in the mailbox.

The refusals in this section and in “The family lock” are new. iris decided them on December 24. The table is `courier-refusals.md`.

## Activation check

`agents delivery check` is a read-only command on natedev. It prints one line for each family, with the repair command when there is one. It returns 0 only when both proofs pass. The route switch `courier.route.<family>` can go to `on` only after a pass. These results are failures:

- no holder, or two holders
- the wrong family, or a family that the tools cannot prove
- an exited holder, or a removed worktree
- a session or a process that is not live
- for Claude: each exit code other than 0 of `cargo-courier listen --check --session <id>`. The command uses the same proof as the sender: the endpoint of the session, the live Claude process with its start time, and the held folder. Code 3 gives the reason in one line. It does not check the duty; the check takes the session from the staff row. hermes builds the command in phase 7. Until then Claude is “not ready”. For Codex the check ends at the live process.
- a staff record on the Mac that differs from the record on natedev, or a Mac that does not answer

`duty_alert.recipient` (`production/duty_alert.py:39`) falls back to a default owner when a duty has no holder. The delivery duties must not use that fallback.

## Displays

A Courier stays a unit in the roster (`message/roster.py:1654-1662`) and in a broadcast (`production/broadcast.py:454`). It gets each broadcast to unit directors one time. The displays need no change for a correct result. The status line can show the duty later, if nate wants it. That is a visible change and needs his approval.

## Phases

| Phase | Content | Needs first | Changes a live route |
| --- | --- | --- | --- |
| 1 | The two duties, the family map, `can_take_duty`, `move_duty`, `delivery_generation`, and tests with a private staff record | Nothing. iris and cliff answered. | No |
| 2 | The family lock at the authority and in the model commands. On main since December 24. | Phase 1 | No |
| 3 | The four conditions in “The family lock”. The exit line and the retirement with one recipient for each duty. The index run after each write of the staff record. On main since December 24. | Phases 1 and 2 on both machines, and `staff-index build` (hermes phase 3) | No |
| 4 | On main since December 25: `agents delivery check`, one notice at the second failed index build in sequence, a pause of 60 s after a build reaches its time limit, and the Courier plugin in `mods/postmaster/hooks/courier.ts` and `courier_register.ts`. `hooks.json` does not name it, so it is off. `hooks.json` can name one file only, and the outbox has that place. Phase 6 selects the way to load it: a separate plugin folder for the Couriers, or the three hooks of `courier_register.ts` in `register.ts`. Only a start of the real Claude Code shows that a hooks file loads, so phase 6 starts one before the switch. Open: the account move, the proof after a restart, and the start order at a restart or reboot. Each one needs a live listener. | Phase 3, and from hermes phase 7: `listen` with one endpoint for each session, and `listen --check` | No |
| 5 | The exit test with two test units: rename, new parent, pause, restart, account move and retirement | Phase 4 | No |
| 6 | nate approves the duties. `hermes` gets `claude-delivery`. The route stays off. | Phase 5 and problem 4 | No |
| 7 | `mercury` moves to Codex and gets `codex-delivery`. The route stays off. | Problems 2 and 3 | No |

Three questions of morty about the Courier plugin (December 25), for the time before it is on:

- **A send that fails after the fetch.** The fetch is no proof of a delivery, and `isDelivered` is no proof either. Only the complete input in the transcript of the recipient confirms a delivery. Without it, `cargo-courier` ends stored mail as uncertain. The body stays, the sender gets one notice, and the owner gets one alert (mercury plan, phase 9, not built on December 25). The route stays off until that phase is in use. Mail that is not stored gives its sender `PENDING` with `do not send again; ask the recipient`. So no loss is silent. The error file is only for a diagnosis. No program sends it to a person; `postmaster.py status` prints the count.
- **Order.** The module does not keep the order of two requests that come close together. Write this in `session-roster.md` before the module is on.
- **A machine without `cargo-courier`.** The module tries a start at most each 60 s for the life of the session, and gives one report. The tries stay: the listener then starts by itself after an installation. Phase 6 loads the module only for the Couriers, so the cost is one failed start each minute for each Courier session. Write this in `session-roster.md` too.

A row gets the `mailbox` field only when both programs of the refusal are new: `session_send.py --refuse` has a member ID and a text since phase 3.

Install phase 3 on both machines before a row gets a delivery duty. An older staff writer ignores the new family in the fence, and then only the check before the change protects the holder. The refusal “changes its program now” stays (iris, December 24): it is part of the family lock, because a change that continues after its fence has no other check.

Install phase 1 on both machines before a row gets a delivery duty. An old copy keeps the duty name, but it refuses the retirement of the holder (`_require_known_retirement_duties`, 7117).

## Exit test

1. Two test units hold the two duties. Each action in the table above runs one time on each.
2. After each action, only the current holder can start a new claim. A claim with the old generation is refused.
3. A missing holder, two holders and a wrong family each give a visible failure or keep the mail.
4. No test reads or writes the live staff record.

Three more cases must pass before nate approves the first holder of a delivery duty (iris, December 24). Phase 3 builds each one. This test proves them.

5. Each program that can change the family of a unit refuses the change for a holder before it stops the session. Run the case one time for each program. The automatic account moves (List 1716) and the restart after a crash are two of the programs.
6. `agents set-model` changes the default of a role to the other family. The holder then restarts on its own family.
7. A change of a holder to a family that the tools do not know is refused. The refusal is the same as for a take of the duty.
