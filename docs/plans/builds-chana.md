# chana

## Source

2026-11-30 13:48 EST

your goal is to start testing hana verify steps on aws - using the lowest cost places you can run tests so we can start to get timing for them - talk to builds and aws to get instructions on how to proceed and do not proceed until you have approval of your approach - work your approach out with builds first and then have builds send it to bob to make sure that it gets in front of Nate to review as an urgent message from builds so it works through whatever review might be happening

## Status

builds said yes to the approach at 13:54 EST, with changes (below). builds sent the plan to bob, urgent, for nate.
No AWS call, run, spend or config change happens before nate approves.
AWS launches work again for claude_commands test runs since 23:30 EST Nov 30 (builds). This plan still needs nate's yes.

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

## Expected daily cost (L929, 18:50 EST)

Measured from the natedev buildlog, Hana steps on Nov 24–30: median 589 steps a day, 23.5 step wall-hours and 67 CPU-hours.
About half of the steps compile (build, check, clippy, doc, mend, nextest). The rest are fmt and taplo.

| Case | USD a day | Basis |
| --- | ---: | --- |
| Fully packed boxes, warm cache | 0.70 | 67 CPU-h × c7a.8xlarge USD 0.334/h ÷ 32 vCPU |
| One warm 32-vCPU box for each step | 7.80 | 23.5 wall-h × USD 0.334/h |
| A cold build on a fresh box for each compile step | 32 | about 300 steps × 18.7 min × USD 0.334/h |
| Kept 340 GiB disk | 0.90 | 340 GiB × USD 0.08/GiB-month ÷ 30 |

Measurements: step counts, wall and CPU hours; Spot prices at 13:01 EST Nov 30; one natedev cold test build of 18 min 43 s.
Estimates: AWS step time equals natedev step time; the cold build time applies to each compile step; the compile share is 52%.
Not counted: Mac Hana steps (no records after Nov 24), boot, source transfer and S3 cost.
A cache or a retained disk keeps the cost under USD 10 a day. A cold box for each step does not.

## Approach

1. Use temporary Spot boxes in the cheapest region with quota. They have no idle cost and no retained disk.
2. Use one fixed Hana commit for every box, so the times compare.
3. Time a cold pass first. Then time a warm pass after a one-line change in one leaf crate.
4. Start with three types: g4dn.2xlarge, m7a.4xlarge and c7a.8xlarge.
5. Run GPU tests only on the GPU type. CPU types run the tests that need no GPU adapter.
6. Run every box through the queue. `gpu_size_trial.py` is a person-only tool (`deploy.py gpu-size-trial run --approve-resources`), so no session runs it.
7. Extend the pinned `hana-gpu` route. It is already a queued per-run Spot route with caps in `cloud_gate.conf`.

Quota, from the local snapshot (aws, 14:00 EST): us-east-2 has G 32 and standard 300 vCPUs. The other 18 regions have G 8 and standard 136.
One g4dn.2xlarge box fits in each region. m7a.4xlarge and c7a.8xlarge use the standard quota, which merge-gate boxes share (up to 8 boxes of 32 vCPUs).
The timing round runs one box at a time, so it fits.

## Delegation Context

- **Project:** claude_commands — the AWS target scripts that run and price build boxes.
- **Project started:** 2026-12-01T15:26:52.964+00:00
- **Stack:** Python 3.13, unittest, basedpyright.
- **Layout:** `scripts/aws_target/` (AWS target code and tests), `docs/as-built/builds-aws-target.md`, `config/`.
- **Key files:** `scripts/aws_target/aws_target.py` — controller tick and hourly read; `scripts/aws_target/hana_spend.py` — Hana ledger rows; `scripts/aws_target/ledger.py` — cost ledger.
- **Test lanes:** `scripts/aws_target/test_*.py`.
- **Build:** none.
- **Test:** named test functions directly; whole modules only through the queue (`copies.py run … gate.py --affected`).
- **Lint:** `basedpyright <changed files>` reports zero errors and zero warnings.
- **Invariants:** no live AWS call, no AWS spend and no config change without nate's yes.

## Phases

### Phase l1041: Hana storage row guard (List 1041 B)

**Status:** done

#### As-built

- The hourly AWS read (`aws_target.py hourly`) runs the step `Hana disk check`: `hana_disk_check(settings_path, directory, *, execute, clock)`.
- The check reads AWS only while a ledger Hana storage row is open, no Hana compute row is open, and `hana/setup.json` names `data_volume` and `region`.
- `describe-volumes` with `InvalidVolume.NotFound`, an empty reply or state `deleted` closes the row at the read time through `HanaSpending.confirm_storage_deleted`. Any other reply keeps the row open.
- A failed read keeps the row open and counts as a failed hourly step.

**Files:**
- `scripts/aws_target/aws_target.py` — `hana_disk_check` and its hourly step.
- `scripts/aws_target/test_aws_target.py` — `HanaDiskCheckTests`.
- `docs/as-built/builds-aws-target.md` — the storage row close rule.

**Gotchas:** the 5 s controller tick makes no AWS call for a box at rest while Hana is off, so only the hourly read sees a disk that AWS removed.

### Phase l1051: default and testing gate types (List 1051)

**Status:** done

#### As-built

- nate: "we should be able to set defaults but they should never limit testing".
- `cloud_gate` has two type keys, working names until nate's word: `instance_types.default` and `instance_types.allowed_for_testing` (an empty value is allowed).
- `config.py` reads them with `default_gate_types`, `testing_gate_types` and `allowed_gate_types` (default types first, then testing types).
- `GatePin.gate_types(values)` gives a run with no `--box-type` only the default types. A `--box-type` run takes a type on either list.
- A `--box-type` type on neither list is refused before the run waits. The reason names both lists.
- Price reads, the AWS page price table and the stack's allowed types cover both lists. The list order breaks an exact price tie.

**Files:**
- `config/cloud_gate.conf`, `config/README.md`, `config/settings-orders.json` — the two keys.
- `scripts/aws_target/config.py` — the type readers.
- `scripts/aws_target/gate_pin.py`, `cloud_gate.py`, `deploy.py`, `aws_target.py`, `ledger.py`, `run_cost.py`, `spot_table.py`, `aws_trial.py` — the readers of the keys.
- `scripts/lib/conf_fixture.py`, `scripts/aws_target/fixtures/cloud_gate.conf` — test settings.
- `docs/as-built/builds-aws-target.md` — the two lists.

**Gotchas:** `gate-deployment.json` keeps its `instance_types` field. It records the stack's allowed types, not the setting key.

### Phase l1023: AWS spend card breakdown (Lists 1023, 1042)

**Status:** done

#### As-built

- nate 09:15 EST: "the aws page must break these costs down - showing the used + the fixed and the total - the approved extra spend should not have the fixed cost represented". nate approved picture 58b35fc5f5fd at 11:42 EST.
- The Today, Yesterday and Month to date cards each show the amount inside the daily limit and the amount outside it, also at zero.
- Each card lists Used, Fixed, Hana storage (a part of Fixed), Booked rest of running machines and Total. Used is machine time inside the daily limit. Outside is machine time only.
- `DailySpend` carries `parts: SpendParts` and `bill_so_far: BillSoFar | None`. Machine usage is a `SpotUsage:` or `BoxUsage:` bill line.
- `spend.day_card` and `spend.month_card` give a `CardSpend`. Month to date is the sum of the day cards of the month, with the ledger estimate for a day whose bill has not settled.
- Yesterday shows the AWS bill so far when the bill has not settled. It names the highest daily limit of that day (List 1042), from `spend.daily_limit_changes`.

**Files:**
- `scripts/aws_target/ledger.py` — `SpendParts`, `BillSoFar`, the day parts.
- `scripts/aws_target/spend.py` — `CardSpend`, the card sums, the daily limit history.
- `scripts/aws_target/aws_page.py`, `scripts/aws_target/aws_prices.html` — the card rows.
- `docs/as-built/builds-aws-target.md` — the card rules.

**Gotchas:** the daily limit history reads `git log` of `aws_target.conf` (about 50 ms each page write). A limit change that is not committed does not show.

### Phase 1: first number with existing code

- Read the natedev buildlog for Hana step times of the last 14 days: wall time, CPU seconds and peak memory for each step.
  Check each file size first. Read line by line under `systemd-run --user --scope --collect -p MemoryMax=2G`. Never load the 16 GB AWS build record whole (bob, 14:49 EST).
- Get the last `hana-gpu` run record from builds. No passed live run is known: the 11-18 pilot was refused in 3 s with no AWS call.
- Run one pinned GPU route run. This run is also the proof of the route.
  A run that names a machine needs a showrunner (List 845). chana sends the command; builds submits it after nate's yes.
  From `~/rust/hana`: `~/.claude/scripts/direct/verify.sh test hana_mimesis_tools --test shader_variants --target hana-gpu`
- Record each stage time: box request, boot, source transfer, cold build, test and result return.
- Cost: about USD 0.15 to 0.60 at the current price. The reservation is about USD 2.
- If the run fails, find the cause with aws before a second run.
- Done when the run time and cost of each stage are in this plan.

### Phase 2: step timing on the pinned route

This phase design goes to bob (aws, 14:00 EST).

- Extend the pinned `hana-gpu` route to take more step kinds: `check`, `lint --check`, `doc`, `build`, `example` and `test`.
- Let the route take a CPU type list as well as the GPU type list. Each type has a price cap in `cloud_gate.conf`.
- The route picks the cheapest region with quota for the requested type.
- One timing request runs a list of steps on one box: a cold pass, then a warm pass.
- It records, for each step: wall time, CPU seconds, peak RSS, exit status and the test count.
- It records the box cost from the ledger after verified termination.
- A new target name or a new key needs nate's yes.
- Fake tests only. No AWS call in this phase. aws reviews the change.
- Done when the change passes its fake tests, aws accepts the review, and it is on main.

### Phase 3: live timing round and report

- builds submits one timing request on each of the three types, one box at a time.
- Use one round cap of USD 6, like the GPU size trial. The account daily and monthly caps also apply.
- Write one table: step by type, with minutes and USD per step, and the natedev time.
- Recommend the cheapest place for each step.
- Done when the table is in this plan and builds sends it to bob.

## Out of scope

- No change to the default route of any Hana step.
- No kept Hana box. A new box image needs a paid image build and nate's word, and nothing is near (aws, 14:00 EST).

## Open points

1. bob: the Phase 2 design, a session route through the queue with caps in config.

builds, 14:03 EST: no `hana-gpu` run record exists. `~/.local/state/buildlog/aws-hana/2026-11.jsonl` has only four `hana-aws` records (11-19, check and clippy), all status 75. Phase 1 is the route proof.

## Approvals that nate gives

1. Phase 1 spend: one GPU route run, reservation about USD 2.
2. Phase 2: any new target name or config key.
3. Phase 3 spend: a round cap of USD 6.
