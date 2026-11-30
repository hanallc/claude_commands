# chana

## Source

2026-11-30 13:48 EST

your goal is to start testing hana verify steps on aws - using the lowest cost places you can run tests so we can start to get timing for them - talk to builds and aws to get instructions on how to proceed and do not proceed until you have approval of your approach - work your approach out with builds first and then have builds send it to bob to make sure that it gets in front of Nate to review as an urgent message from builds so it works through whatever review might be happening

## Status

builds said yes to the approach at 13:54 EST, with changes (below). builds sent the plan to bob, urgent, for nate.
No AWS call, run, spend or config change happens before nate approves.

## Goal

Run each Hana verify step on AWS Spot boxes at the lowest cost.
Record the wall time and the USD cost of each step on each box type.
Compare each step with its natedev time.

The steps are `check`, `lint --check`, `doc`, `build`, `example` and `test`.
`final` is `check` plus `test`, so it gets no separate time.

## What exists

| Route | State on 2026-11-30 |
| --- | --- |
| Kept Hana box (`hana-aws`) | One m7a.4xlarge Spot box in us-east-2, check and lint only, retained 300 GiB disk. `hana_aws.conf` is `enabled=off` since 11-28 19:21: "Hana on AWS stays off until its new image". The box is idle-stopped. |
| Pinned GPU route (`hana-gpu`) | One temporary g4dn.2xlarge or g6.2xlarge box runs one nextest selection, `hana_mimesis_tools:shader_variants`. `hana_gpu_route_enabled=on`. |
| Per-run gate boxes (`claude-aws`) | Each run takes the cheapest type, region and zone of 19 regions. claude_commands tests only. |
| GPU size trial | It prepares a Hana source tar, locked Cargo inputs and a Nix closure. It runs one temporary box at a time under a USD cap and confirms cleanup. |

Lowest Spot prices in the saved snapshot, read 13:01 EST:

| Type | vCPU / GiB | USD/h | Region |
| --- | --- | ---: | --- |
| g4dn.2xlarge | 8 / 32, T4 GPU | 0.099 | eu-west-3 |
| m7a.4xlarge | 16 / 64 | 0.178 | eu-south-2 |
| m7a.8xlarge | 32 / 128 | 0.327 | eu-south-2 |
| c7a.8xlarge | 32 / 64 | 0.334 | eu-south-2 |
| m7a.4xlarge (kept box region) | 16 / 64 | 0.317 | us-east-2 |

The cheapest box per hour is not always the cheapest box per step. The timing gives the price per step.

## Approach

1. Use temporary Spot boxes in the cheapest region with quota. They have no idle cost and no retained disk.
2. Use one fixed Hana commit for every box, so the times compare.
3. Time a cold pass first. Then time a warm pass after a one-line change in one leaf crate.
4. Start with three types: g4dn.2xlarge, m7a.4xlarge and c7a.8xlarge.
5. Run GPU tests only on the GPU type. CPU types run the tests that need no GPU adapter.
6. Reuse the GPU size trial code for source, launch, cost cap and cleanup.

## Phases

### Phase 1: first number with existing code

- Read the natedev buildlog for Hana step times of the last 14 days: wall time, CPU seconds and peak memory for each step.
- Run one pinned GPU route run. The route exists and is on.
  A run that names a machine needs a showrunner (List 845). chana sends the command; builds submits it after nate's yes.
  From `~/rust/hana`: `~/.claude/scripts/direct/verify.sh test hana_mimesis_tools --test shader_variants --target hana-gpu`
- Record each stage time: box request, boot, source transfer, cold build, test and result return.
- Cost: about USD 0.15 to 0.60 at the current price. The reservation is about USD 2.
- Done when the run time and cost of each stage are in this plan.

### Phase 2: step timing trial command

- Add one command that runs a list of Hana verify steps at one commit on one temporary Spot box.
- The command takes the type. It picks the cheapest region with quota for that type.
- It records, for each step: wall time, CPU seconds, peak RSS, exit status and the step count.
- It records the box cost from the ledger after verified termination.
- It reuses the GPU size trial preparation, reservation, lifetime and cleanup.
- If `gpu_size_trial.py` is a person-only tool, no session runs it. Then the new command gets its own route through the queue.
- Fake tests only. No AWS call in this phase.
- Done when the command passes its fake tests and aws accepts the review.

### Phase 3: live timing round and report

- Run the command once on each of the three types, one box at a time.
- Use one trial cap of USD 6, like the GPU size trial. The account daily and monthly caps also apply.
- Write one table: step by type, with minutes and USD per step, and the natedev time.
- Recommend the cheapest place for each step.
- Done when the table is in this plan and builds sends it to bob.

## Out of scope

- No change to the default route of any Hana step.
- No change to the kept Hana box or its image.

## Questions for aws

1. Is the pinned GPU route ready for a live run now? Which run last passed?
2. Should the step trial be a new mode of `gpu_size_trial.py`, or a new module? I propose that chana writes it and aws reviews it.
3. Which regions have the quota for the three types now?
4. Is the new kept box image near? If it is, should this work time `check` and `lint` on it too?
5. Is `gpu_size_trial.py` a person-only tool?

aws works on I221 first, so its answers come after that fix.

## Approvals that nate gives

1. Phase 1 spend: one GPU route run, reservation about USD 2.
2. Phase 3 spend: a trial cap of USD 6.
3. Any new config key for the trial cap or lifetime.
