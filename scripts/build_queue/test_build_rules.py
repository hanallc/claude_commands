"""Check the build rules against the local admission walk and service.

Rule 8 gap for Mac and AWS. The local walk cannot test remote limit isolation.
The Mac sets capacity in build_targets.py:495 and checks claim overlap in mac_test.py:2285.
The AWS cloud pass applies a shared slot limit in admission_service.py:2753.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import combinations, permutations, product
import os
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Literal, override
import unittest
from unittest import mock

from scripts.build_queue import admission_protocol as wire
from scripts.build_queue import admission_records as records
from scripts.build_queue import admission_service as service
from scripts.build_queue.admission_test_support import AdmissionFixture
from scripts.build_targets import target_config
from scripts.lib import conf
from scripts.lint import memory_admit
from scripts.mac_test import mac_test
from scripts.message.unit_labels import UnitLabels

# The Mac limit key name waits for nate (slots-model review, part 3b). It is not decided.
PROVISIONAL_MAC_LIMIT_KEY = "max_runs.mac.hana"


Machine = Literal["natedev", "mac", "aws"]
MACHINES: tuple[Machine, ...] = ("natedev", "mac", "aws")
REPOSITORIES = ("claude_commands", "hana", "cargo-liner")
NOW = 100.0
MERGE_UNIT = "natemerge"
PLACE_WAIT_UNITS = ("alpha", "beta", "gamma")


@dataclass(frozen=True)
class RunRequest:
    pid: int
    repository: str
    machines: frozenset[Machine]
    need: int
    unit: str = "fixture"


@dataclass(frozen=True)
class RunningRun:
    request: RunRequest
    machine: Machine


@dataclass(frozen=True)
class QueueScenario:
    limits: Mapping[str, int]
    free_memory: int
    running: tuple[RunningRun, ...]
    waiting: tuple[RunRequest, ...]
    held_verify_places: Mapping[str, int]


def queue_scenarios() -> Iterator[QueueScenario]:
    random = Random(20261122)
    named_sets = tuple(frozenset(names) for size in range(1, len(MACHINES) + 1)
                       for names in combinations(MACHINES, size))
    sets_by_machine = {machine: tuple(names for names in named_sets if machine in names) for machine in MACHINES}
    remote_sets = tuple(names for names in named_sets if "natedev" not in names)
    for first, second, third in permutations(REPOSITORIES):
        for first_limit, first_running, first_held, second_limit in product(range(4), range(2), range(2), range(1, 5)):
            limits = {first: first_limit, second: second_limit, third: random.randrange(4)}
            held_verify_places = {first: first_held, second: random.randrange(second_limit), third: random.randrange(4)}
            assignments: list[tuple[str, Machine]] = [(first, "mac"), (second, "aws")]
            assignments.extend((first, "natedev") for _ in range(first_running))
            assignments.extend((second, "natedev") for _ in range(second_limit - 1 - held_verify_places[second]))
            assignments.extend((third, "natedev") for _ in range(random.randrange(4)))
            running = tuple(
                RunningRun(RunRequest(pid, repository, random.choice(sets_by_machine[machine]),
                                      random.randint(1, 4) * records.GIB), machine)
                for pid, (repository, machine) in enumerate(assignments, 100)
            )
            remote_waiter = RunRequest(199, first, random.choice(remote_sets), records.GIB)
            waiting = (remote_waiter, *(
                RunRequest(pid, repository, random.choice(sets_by_machine["natedev"]),
                           random.randint(1, 4) * records.GIB, MERGE_UNIT if pid == 203 else "fixture")
                for pid, repository in enumerate((first, first, second, first, first, third, second), 200)
            ))
            # Give all local requests room so the test does not decide the memory order.
            free_memory = (sum(run.request.need for run in running if run.machine == "natedev")
                           + sum(run.need for run in waiting if "natedev" in run.machines)
                           + random.randint(1, 8) * records.GIB)
            yield QueueScenario(limits, free_memory, running, waiting, held_verify_places)


def local_reservation(run: RunRequest) -> records.Reservation:
    return {"pid": run.pid, "start_time": str(run.pid), "need": run.need, "repo": run.repository, "step": "gate",
            "worktree": "", "admitted_at": "", "sidecar": "", "test_threads": records.NoTestWidth(),
            "call_id": records.NoCallRecord(), "unit": run.unit}


def running_step(run: RunningRun) -> records.RunningStep:
    request = run.request
    memory = (records.MeasuredMemory(0, anonymous=records.AnonymousRunUse(0)) if run.machine == "natedev"
              else records.RemoteMemoryUnavailable("remote fixture step"))
    return records.RunningStep("", "", "gate", "", request.need, memory, pid=request.pid,
                               unit=request.unit, project=request.repository, assignment_host=run.machine)


def local_inputs(scenario: QueueScenario) -> records.QueueInputs:
    ordered: list[tuple[Path, records.Waiter]] = [
        (Path(str(run.pid)), {"pid": run.pid, "start_time": str(run.pid), "need": run.need, "since": NOW - 10 + index,
                             "repository_name": run.repository, "step": "gate", "unit": run.unit})
        for index, run in enumerate(scenario.waiting) if "natedev" in run.machines
    ]
    return records.QueueInputs(
        ordered, tuple(running_step(run) for run in scenario.running),
        tuple(local_reservation(run.request) for run in scenario.running if run.machine == "natedev"),
        records.HostMemory(scenario.free_memory, scenario.free_memory), records.NO_PRESSURE_HOLD,
        records.ReadyToStart(), NOW, local_machine="natedev", verify_run_counts=scenario.held_verify_places,
    )


def local_policy(scenario: QueueScenario) -> records.AdmissionPolicy:
    return records.AdmissionPolicy(
        records.AdmissionTiming(0, 60, 0, 60), records.PressurePolicy(1, 1), records.PeakHold(0),
        safety_bytes=0, progress_lookahead_percent=0,
        repository_runs=records.RepositoryRunLimits(
            {f"natedev.{repository}": limit for repository, limit in scenario.limits.items()}, MERGE_UNIT),
    )


class BuildRulesTests(unittest.TestCase):
    repository_place_regressions: tuple[str, ...] = ()

    @override
    def setUp(self) -> None:
        test = self.id().rsplit(".", 1)[-1]
        if test == "test_repository_place_follows_bump_then_arrival":
            self.repository_place_regressions = self.repository_place_checks(reload_service=False)
        elif test == "test_repository_place_keeps_arrival_and_bump_after_reload":
            self.repository_place_regressions = self.repository_place_checks(reload_service=True)

    def test_local_walk_preserves_the_build_rules(self) -> None:
        for index, scenario in enumerate(queue_scenarios()):
            with self.subTest(scenario=index):
                self.check_local_walk(scenario)

    def check_local_walk(self, scenario: QueueScenario) -> None:
        inputs = local_inputs(scenario)
        result = memory_admit.head_policy(inputs, inputs.now, local_policy(scenario), records.NextStartAt(NOW))
        waiting = [run for run in scenario.waiting if "natedev" in run.machines]
        self.assertEqual([row.waiter["pid"] for row in result.walk], [run.pid for run in waiting],
                         "Rule 7: The walk must account for each local waiter.")
        active = Counter(run.request.repository for run in scenario.running if run.machine == "natedev")
        active.update(scenario.held_verify_places)
        for run, row in zip(waiting, result.walk, strict=True):
            repository = run.repository
            limit = scenario.limits[repository]
            used = active[repository]
            decision = row.decision
            self.assertTrue(decision.room.passes, "Rule 8: The fixture must give the waiter enough memory.")
            if isinstance(decision.order_hold, records.HeldBehindHead):
                self.assertEqual(decision.order_hold.waiter.get("repository_name"), repository,
                                 "Rule 8: A repository limit must delay only that repository.")
            if run.unit == MERGE_UNIT:
                self.assertEqual(decision.state, "admit", "Rule 10: natemerge can start above the limit.")
            elif used >= limit:
                self.assertIsInstance(decision.run_limit, records.RunLimitWait,
                                      "Rule 11: The walk must apply the supplied limit.")
                assert isinstance(decision.run_limit, records.RunLimitWait)
                self.assertEqual(decision.run_limit.used, used,
                                 "Rule 7: Count held places and admitted runs in this repository. A waiter uses zero places.")
                self.assertEqual(decision.run_limit.limit, limit, "Rule 11: Use the supplied repository limit.")
                self.assertEqual(decision.state, "hold", "Rule 11: Hold a run when it reaches the supplied limit.")
                continue
            else:
                self.assertEqual(decision.state, "admit", "Rule 7: A waiting run must leave room for this run.")
            active[repository] += 1

    @unittest.expectedFailure
    def test_repository_place_follows_bump_then_arrival(self) -> None:
        # admission_service.py:2013 uses connection order. This is fixed by slotfix.
        self.assertEqual(self.repository_place_regressions, (), "Rule 12: Use the bump and arrival order.")

    @unittest.expectedFailure
    def test_repository_place_keeps_arrival_and_bump_after_reload(self) -> None:
        # admission_service.py:2028 resets the arrival time. This is fixed by slotfix.
        self.assertEqual(self.repository_place_regressions, (), "Rule 12: Reconnect must keep the first arrival times.")

    def repository_place_checks(self, *, reload_service: bool) -> tuple[str, ...]:
        """Run the fixture in setUp so its errors stay outside expectedFailure."""
        regressions: list[str] = []
        for index, arrivals in enumerate(permutations(PLACE_WAIT_UNITS)):
            bumped = arrivals[1 + index % 2]
            try:
                with TemporaryDirectory() as directory, mock.patch.dict(os.environ, CONF_DIR=directory):
                    with AdmissionFixture(root=Path(directory)) as fixture:
                        regressions.extend(self.check_repository_place_scenario(
                            fixture, arrivals, bumped, reload_service=reload_service))
            except AssertionError as error:
                raise RuntimeError(f"Repository place fixture failed for {arrivals} with bump {bumped}: {error}") from error
        return tuple(regressions)

    def check_repository_place_scenario(self, fixture: AdmissionFixture, arrivals: tuple[str, ...],
                                        bumped: str, *, reload_service: bool) -> list[str]:
        config = fixture.root / "build_admission.conf"
        host = fixture.server.host
        _ = config.write_text(config.read_text() + f"\nmax_runs.{host}.fixture=1\nmax_runs.exempt_unit={MERGE_UNIT}\n")
        holder = self.repository_place_request(fixture, 0, "holder")
        self.assertEqual(fixture.server.handle_request(self.legacy_slot_request(holder)), [wire.Ok()])
        _ = fixture.finish_step(holder)
        self.assertEqual(self.repository_place_owners(fixture), {holder.owner.pid})

        requests: list[wire.AdmitRequest] = []
        for sequence, unit in enumerate(arrivals, 1):
            fixture.clock.advance(sequence)
            request = self.repository_place_request(fixture, PLACE_WAIT_UNITS.index(unit) + 1, unit)
            requests.append(request)
            self.wait_for_repository_place(fixture, request)
        labels = {unit: UnitLabels(unit, unit=unit) for unit in arrivals}
        with mock.patch.object(memory_admit, "priority_labels", return_value=labels):
            change = wire.PrioritySetRequest("bump", bumped, "fixture work", MERGE_UNIT)
            self.assertEqual(fixture.completed_queue_change(change), [wire.Ok()])
        priority = fixture.server.priority
        assert isinstance(priority, records.QueuePriority)
        self.assertEqual([entry["unit"] for entry in priority.entries], [bumped])
        self.assertEqual(self.repository_place_owners(fixture), {holder.owner.pid})

        if reload_service:
            first_arrivals = {request.owner.pid: request.since for request in requests}
            self.assertEqual(self.repository_wait_arrivals(fixture), first_arrivals)
            self.assertEqual(service.read_state(fixture.state_dir).priority, priority)
            fixture.clock.advance(20)
            fixture.restart()
            self.assertEqual(fixture.server.priority, priority)
            restored = {place.owner.pid: place.since for place in fixture.server.places.values()
                        if place.owner.pid in first_arrivals}
            for request in reversed(requests):
                fixture.clock.advance(1)
                self.wait_for_repository_place(fixture, request)
            reconnected = self.repository_wait_arrivals(fixture)
            self.assertEqual(reconnected.keys(), first_arrivals.keys())
            if reconnected != first_arrivals:
                return [f"{arrivals}: first arrivals {first_arrivals}, after reconnect {reconnected}"]
            self.assertEqual(restored, first_arrivals, "Rule 12: The service must restore the saved places.")

        current = holder.owner.pid
        wanted = (bumped, *(unit for unit in arrivals if unit != bumped))
        units_by_pid = {request.owner.pid: request.identity.unit for request in requests}
        granted: list[str] = []
        for _ in wanted:
            fixture.allow_next_start()
            fixture.end_fixture_owner(current)
            _ = fixture.run_pass()
            current, = self.repository_place_owners(fixture)
            granted.append(units_by_pid[current])
        actual = tuple(granted)
        if reload_service:
            self.assertEqual(actual, wanted, "Rule 12: Reload must keep the grant order.")
        if actual != wanted:
            return [f"{arrivals}: expected grant order {wanted}, actual grant order {actual}"]
        return []

    def repository_place_request(self, fixture: AdmissionFixture, sequence: int, unit: str) -> wire.AdmitRequest:
        owner = fixture.fixture_owner(8_000_000 + sequence, str(sequence + 1))
        request = fixture.request(owner=owner, need=records.GIB, run=wire.RunIdentity(owner.pid, owner.start_time))
        verify = records.VerifyCall("test", "verify test", 1, 1)
        return replace(request, identity=replace(request.identity, session_id="", unit=unit, verify=verify))

    def legacy_slot_request(self, request: wire.AdmitRequest) -> wire.VerifyRunSlotRequest:
        return wire.VerifyRunSlotRequest(request.owner, "fixture", "", request.identity.unit,
                                         worktree=request.cwd, verify=request.identity.verify)

    def wait_for_repository_place(self, fixture: AdmissionFixture, request: wire.AdmitRequest) -> None:
        reason = records.RunLimitWait(1, 1, "fixture", fixture.server.host)
        peer = fixture.connect(self.legacy_slot_request(request))
        replies = peer.replies()
        if replies != [wire.Ok()]:
            self.assertTrue(replies)
            self.assertEqual(replies, [wire.VerifyRunSlotWaiting(reason)] * len(replies))
            return
        # slotfix acknowledges the legacy request and waits at local memory admission.
        peer = fixture.connect(request)
        _ = fixture.run_pass()
        replies = peer.replies()
        waits = [reply for reply in replies if isinstance(reply, wire.Wait)]
        self.assertTrue(replies)
        self.assertEqual(waits, replies)
        self.assertEqual(waits[-1].snapshot.decision.run_limit, reason)

    def repository_wait_arrivals(self, fixture: AdmissionFixture) -> dict[int, float]:
        _ = fixture.run_pass()
        reply, = fixture.server.handle_request(wire.ViewRequest())
        assert isinstance(reply, wire.ViewReply)
        return {row["pid"]: row["since"] for _, row in reply.reading.ordered}

    def repository_place_owners(self, fixture: AdmissionFixture) -> set[int]:
        return {slot.owner.pid for slot in fixture.server.verify_run_slots.values()}

    @unittest.expectedFailure
    def test_one_machine_for_the_whole_run(self) -> None:
        # verify.sh:3118 chooses a machine for each step.
        read = target_config.step_route(local=False, mac_only=False, target="mac", writes_tree=False)
        write = target_config.step_route(local=False, mac_only=False, target="mac", writes_tree=True)
        self.assertEqual(read, write, "Rule 4: The steps of one run must stay on the same machine.")

    @unittest.expectedFailure
    def test_mac_uses_the_repository_run_limit(self) -> None:
        # mac_test.py:721 fixes the Mac capacity at one before it reads a setting.
        paths = mac_test.StatePaths(Path("fixture"), platform="macos")
        scope = mac_test.RepositoryScope("hana")
        source = paths.directory / "build_admission.conf"
        settings = conf.ConfigRead(source, source, conf.settings(f"{PROVISIONAL_MAC_LIMIT_KEY}=2\n"), False)
        slots = mac_test.slot_capacity(paths, scope, configuration=settings)
        self.assertEqual(slots, 2, "Rules 6 and 11: The Mac must use the configured repository limit.")
