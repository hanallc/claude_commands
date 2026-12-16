# L2760: each fact of a request is one explicit field

Order: nate via bob, Dec 12 12:06 and 12:10 HKT. Producer: bob. Owner: queue unit.

Status (Dec 16): L2602 part a removed the `asked` field, the producer ask and `refuse-machine`. No caller word names a machine. A unit asks its producer in a normal message, and the producer runs `allow-machine`. The `asked` text below is history.

## Rule

1. A request carries each fact in one field. The field has a value or says "none".
2. Nobody infers a fact from a route, a candidate list, a command word, a reason string or a settings file.
3. Machine: the queue assigns it. No field names a machine; a producer permission (`allow-machine`) pins it (L2602 part a).

## The fields

| Field | Values | Set by |
| --- | --- | --- |
| `facts` | a set of `StepFact` (macOS, Linux only, GPU, tree write, natedev only) or empty | the code of the step: `step_route` inputs, `gate.py` natedev-only flags, `--gpu-targets` |
| `kind` | a `CommandKind` | always sent; the queue refuses a request without one. `CommandKindNotSent` stays only to read saved records |
| `reservation` | `ParentReservation(id)` or `NoParentReservation()` | the client, from the reserved-step marker |
| `aws_only` | a `GatePin` on the constraints (`NO_PIN` when unpinned) | `gate.py` pin flags (List 931), as a field and not an argv read; the host evidence key carries it |

The queue builds the route, the candidates and the selection from these fields and its own configuration at each pass.
The client sends no route pin, no candidate list and no exclusions read from the configuration.

## Where inference is now, and what replaces it

| # | Place (main a4d78b7938) | Infers | Replacement |
| --- | --- | --- | --- |
| 1 | `named_machines.py:116-119` | a machine from `gate_targets.caller_supplied` | `asked` |
| 2 | `named_machines.py:122-123` | a machine from a `PinnedHost` selection | `asked`; the queue makes selections |
| 3 | `named_machines.py:125-129` | a machine from a candidate with an explicit settings file | goes away; the queue builds candidates |
| 4 | `named_machines.py:130-132` (gatepin 99ce3075f3 patches it) | a machine from a `PinnedTarget` route | `asked` |
| 5 | `named_machines.py:133-134`, `_local_by_code` :176 | a local claim from a `LocalRequired` route | `facts` or `asked` |
| 6 | `named_machines.py:135-144` | a machine from the kept candidates of a configured order | goes away |
| 7 | `named_machines.py:147` `request_fact` | a step fact from the route or a Mac-only selection | `facts` |
| 8 | `named_machines.py:155` `unreadable_step`, :204 `unproved_fields` | whether the queue can read the step | `kind` is required; the repository stays a field |
| 9 | `admission_wire.py:684` `local_from_configuration` | a local route that the configuration made | goes away |
| 10 | `admission_service.py:10184` `_proved_pins` | which pins the queue proved itself | goes away; the queue makes the pins |
| 11 | `first_step.py:493` | a `PinnedTarget` route from one configured target | goes away |
| 12 | `first_step.py:388` `gate_targets`, `gate_targets.py:168` `eligible_gate_targets` (client) | the targets from the configuration, at the client | the queue reads them each pass |
| 13 | `gate_targets.py:96` `with_current_gate_targets` | old exclusions from reason strings | goes away; old requests read as `NoAskedMachine()` |
| 14 | `gate_targets.py:85` `aws_first_holds` | AWS first from `caller_supplied` | AWS first applies when `asked` is none |
| 15 | `gate_targets.py:139` `natedev_only_flag`, `build_steps.py:165` | a step fact from argv | `facts` |
| 16 | `gate_targets.py:39` `uses_parent_reservation` | a parent reservation from argv | `reservation` |
| 17 | `gate_pin.py:103` `command_pin` (via `first_step.py:51`) | an AWS-only pin from argv | `aws_only` |
| 18 | `build_steps.py:103` `command_program` (in `admission_service._lane_eligibility`) | a gate from the program name | the `gate_targets` field: only a gate request carries it |

The caller role (`named_machines.caller_role`, the process chain and the run record) is a proof, not an inference. It stays.

## A machine in `asked`: the queue asks the producer

1. The queue finds the producer from the caller's staff row: a worker's unit (`permission_holder`), then the producer of that production.
2. A matching `allow-machine` permission (List 2602) admits the run at once, as now.
3. With no permission, the run waits in the queue. It gets no refusal. The Builds page and the client wait line show: "<member> asks for a machine: <machine>. Waits for producer <name>.".
4. The queue sends the producer one `--urgent` message. It names the member, the machine, the command and the run, and gives two answers:
   - `admission_client.py allow-machine <member> <machine> --until <time> "<reason>"` (exists). The waiting run takes it at the next pass.
   - `admission_client.py refuse-machine <member> "<reason>"` (new). The waiting run ends with the producer's reason.
5. A producer caller is not asked: its own word is its permission.
6. The caller can stop the run as now. A run that ends takes its ask away.

## Configuration

No new config key. A time limit on the producer wait would need a key and a name item for nate, so the design has none.

## bob's answers (Dec 12, 12:20 HKT)

1. One ask covers the whole asked list.
2. `refuse-machine` is built. An ask has two answers. A refusal ends the wait with the producer's reason.
3. A request with no fields reads as `NoAskedMachine()`, and the queue assigns it. Old clients get no guard.
4. Nothing is built for a producer who does not answer: no time limit, no repeat, no key (point 681 goes to nate).
5. The wait line and the urgent ask use nate's words: "asks for a machine". They use no internal names.

## Phases (tip times HKT, Dec 12)

Each phase keeps today's guard on a fact until a field replaces it, so no phase opens a way around the rule.

| Phase | Work | Tip |
| --- | --- | --- |
| A | `asked` on the wire; clients set it; rows 1, 4 and 11 go; old requests read as none | 13:30 |
| B | `facts`, `kind`, `reservation`, `aws_only`; rows 5, 7, 8, 9, 15-18 | 18:30 |
| C1 | producer ask and `refuse-machine` (built, Dec 12 13:50) | 14:30 |
| C2 | candidates and selection in the service; rows 2, 3, 6, 10, 12-14 (built, Dec 12 14:05) | 21:30 |
