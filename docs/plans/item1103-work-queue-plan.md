# List 1103: work queue and org chart view — phased plan

Owner: sdlc. Producer: morty. Model: `~/rust/hanadocs/morty/work-queue-model.md` (nate approved it on Dec 1 2026).
Approved picture: `~/rust/hanadocs/morty/mockups/studio/org-chart-view/` (nate approved it on the Images page, Dec 1 2026 16:22 EST).

Priority: this work comes after List 713 and the Studio design tip (List 1031, 1084, 1087, 1088, 1089, 1090).
No run of this plan takes the queue place of those runs.

## Answers to the 8 open points of the model

1. **Several Working items.** An owner can have several Working items. Items in one tip share a `work_group` (the tip branch) and one time. The view shows a group as one block with its items under it.
2. **Steps after the code.** The item stays Working. A step line shows the step and its time: `Building` (test run in the queue), `In merge line` (in a merge batch), `Merging` (batch run). The unit and the merge tools write the step; the time comes from the queue place.
3. **Delivered** means on main. This is the meaning in the_list.py now (`_ON_MAIN_STATES`). A change that needs a rebuild or restart goes on the change review list as now; the item state does not wait for it.
4. **The 638 showrunner-owned items.** Phase 3 makes one list for each showrunner: each item gets a unit, or stays with the showrunner as its own work, or goes to its producer. The showrunner decides; morty gets the written list before the move.
5. **The unit field** goes away. The owner is the unit. Phase 3 uses the unit field to set the owner, then removes the field. A planned unit with no start yet is the owner of a Queued item.
6. **New to Queued.** The showrunner moves an item to Queued in the turn that it names the owner, at the bottom of that owner's queue. It goes to the top only on nate's word or the producer's top priority flag.
7. **A showrunner's view.** The org chart is that view: a click on a showrunner opens its own queue and the counts of its units; a click on a unit opens that unit's queue.
8. **Mockup first.** The item keeps its queue place while it waits for nate's answer. It shows the Needs me mark.

## Phases

| Phase | Unit | After | Can run with | Tip (EST) | Main (EST) |
| --- | --- | --- | --- | --- | --- |
| 1. Queue data | phases | its List 1102/1100 tip | — | Dec 2 03:00 | Dec 2 06:00 |
| 2. Org chart and queue view | unit-board | Phase 1 on main; the Studio design tip sent | 3, 4 | Dec 2 12:00 | Dec 2 15:00 |
| 3. Owner rule and record move | phases | Phase 1 | 2, 4 | Dec 2 09:00 | Dec 2 12:00 |
| 4. Marks | devtools | Phase 1; List 1098 tip sent | 2, 3 | Dec 2 10:00 | Dec 2 13:00 |
| 5. Instructions | admin-console | Phases 3 and 4 on main; List 713 and 1104 on main | — | Dec 2 16:00 | Dec 2 18:00 |

First time on main: Phase 1, about 06:00 EST on Dec 2. The view shows real queues when Phase 2 is on main, about 15:00 EST on Dec 2.
All times assume the queue rate of Dec 1 (about 2.6 starts per hour). Each unit gives its own time when its phase starts.

### Phase 1: Queue data (phases)

- the_list.py: new state `Queued`. A Queued item has an owner and a place in that owner's queue.
- One queue for each owner, in one order. Commands: `queue <id>` (bottom), `queue <id> --top`, `move <id> --before <id>`, `start <id>` (to Working).
- Read: `the_list.py queue --owner <staff id>` prints Working, Queued, New in order. The view and the org chart counts use the same read.
- `work_group` field: the tip branch of a Working item (point 1).
- Old states stay in this phase. The queue read shows a Needs me, Blocked or Paused item at its place with that word as its mark, so the view is right before Phase 4.
- Tests: queue order, move, start, the read on a copy of the live List.

### Phase 2: Org chart and queue view (unit-board)

- Studio: the view switch "List" / "Org chart", the chart, and the open queue, as the approved picture shows (notes 1-13).
- Reporting lines: a new staff field `producers` on each unit row (a list of producer staff ids). It is set from morty's map. A showrunner shows under each producer of its units, with only the units of that producer.
- Count: Working + Queued + New of the person's own queue, from the Phase 1 read.
- Drag to reorder the Queued part; New rows have Bottom of queue, Top of queue and Start now. All use the Phase 1 commands.
- Headshots: the five producers have pictures; others show the initial in a circle.
- Proof: one dark desktop picture of the live view beside the approved picture, to morty.

### Phase 3: Owner rule and record move (phases)

- Dry run: one list for each showrunner of its owned open items, with the proposed owner (the unit field, else the showrunner) and the state (New, Queued, Working).
- Each showrunner corrects its list. morty gets all lists before the write.
- Write: owner from the list; New or Queued at the bottom in the old item order; Working stays Working.
- Then the unit field goes: the Studio Unit chip and column go, and the_list.py refuses the field.
- Tests: the move on a copy of the live List; a rerun changes nothing.

### Phase 4: Marks (devtools)

- Needs me, Blocked and Paused become marks: a `marks` field on the item. The item keeps its state and its queue place. A mark ends when its wait ends.
- A question on a work item is the `New answer` mark until nate reads it. Answered stays only for an item of type Question (this builds on List 1102).
- The step line of point 2 (`Building`, `In merge line`, `Merging`) with its time.
- Migration of the records that have these states now: each gets the state it had before the wait (from its log), else Working, and the mark.
- Tests: each mark set and cleared; the migration on a copy of the live List.

### Phase 5: Instructions (admin-console)

- showrunner:produce: name the owner and move the item to Queued in the same turn, at the bottom (point 6); a group of items in one tip shares one `work_group`.
- unit:direct: `start` an item when work starts; write the step line; several Working items in one tip.
- producer:produce and producer:morty: the producer drives the item and sets the top priority flag; the queue order belongs to the owner.
- docs/production_format.md and the Studio help text: the owner rule, the states and the marks.

## Changes that need nate's word

morty asks nate once for all of these.

1. New state name `Queued`.
2. Needs me, Blocked and Paused stop being states and become marks. New mark name `New answer`.
3. New step names `Building`, `In merge line`, `Merging`.
4. New staff field `producers` on unit rows.
5. The unit field goes away; the Studio Unit chip and column go.
6. Command file changes: `commands/showrunner/produce.md`, `commands/unit/direct.md`, `commands/producer/produce.md`, `commands/producer/morty.md`, `docs/production_format.md`.

Phase 1 needs only item 1. Phases 1 and 2 can start on item 1 and item 4 alone.
