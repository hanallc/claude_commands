"""Check the Build limits section with published records and private fixture settings."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from concurrent.futures import Future
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Thread
from typing import cast
from unittest import mock
from xml.etree import ElementTree

from scripts.aws_target import gpu_size_trial, hana_box, hana_placement
from scripts.build_queue import admission_protocol as wire, admission_records as records, limits_view, placement, queue_view
from scripts.build_queue import snapshot_codec, test_memory_hover
from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
from scripts.build_queue.admission_wire import ReservedCloudSlot
from scripts.build_queue.cloud_progress import NoCloudProgress
from scripts.build_queue.progress_profile import NoCounter
from scripts.build_queue.queue_fixture import fixture_reservation, head_reading, write_process
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.build_queue.test_queue_view import cloud_reading
from scripts.build_targets import target_config, targets
from scripts.build_targets.execution_transport import HanaControlTransport
from scripts.buildlog import machine_facts, repository
from scripts.lib import conf, process_start
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test import claim_state, eligibility, mac_test
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture


def wait_names(groups: Mapping[str, limits_view.WaitGroup]) -> dict[str, list[str]]:
    return {group.words.one: group.names for group in groups.values()}


class BuildLimitsTests(unittest.TestCase):
    hana_origin: str = "https://example.invalid/team/hana"

    def test_the_first_live_read_shows_the_same_repositories_as_the_one_time_read(self) -> None:
        reading = head_reading()
        now = reading.explanation.now

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "build_targets.conf"
            _ = path.write_text("repositories=project quiet project\n")
            config = conf.read(path)
            with (mock.patch.object(conf, "read", return_value=config),
                  mock.patch.object(limits_view, "aws_routes", return_value=limits_view.AwsRoutes()),
                  mock.patch.object(limits_view, "spending", return_value=limits_view.Metric("money", None, None)),
                  mock.patch.object(Thread, "start")):
                once = limits_view.background_once(now, reading)
                live = limits_view.LimitsRefresh(10, 10).current(reading, 0, now)
            for saved in (once, live):
                shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
                self.assertEqual([row.name for row in shown.repositories], ["project", "quiet"])
                self.assertFalse(shown.repositories_unavailable)

    def test_a_linked_worktree_counts_in_its_configured_repository_row(self) -> None:
        base = head_reading()
        origin = "https://example.invalid/team/upstream"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "rust/project"
            linked = root / "rust/branch"
            source.mkdir(parents=True)
            env = fixture_git_environment(root)

            def git(*arguments: str) -> None:
                _ = subprocess.run(["git", "-C", str(source), *arguments], env=env,
                                   check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)

            git("init", "-q")
            git("remote", "add", "origin", origin)
            _ = commit_repository(source, "Fixture", allow_empty=True, env=env)
            git("worktree", "add", "--detach", str(linked))
            _ = (root / "build_targets.conf").write_text("repositories=project\n")
            with mock.patch.dict(os.environ, {"HOME": str(root), "CONF_DIR": str(root)}):
                keys = limits_view.read_repository_keys()
                origins = limits_view.Origins().refresh((str(linked),))
            self.assertEqual(keys, frozenset({"project"}))
            self.assertEqual(origins.resolve("", str(linked)), origin)

        reservation: records.Reservation = {**fixture_reservation(101, 0, step="gate", folder=str(linked)),
                                            "repo": "project"}
        policy = records.RepositoryRunLimits({"natedev.project": 2})
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, repository_runs=policy),
            local_occupancy=records.LocalAdmissionOccupancy((reservation,), {})))
        saved = limits_view.Background(keys, limits_view.Metric("money", None, None), origins=origins)
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual((row.name, row.natedev.used, row.natedev.limit, shown.natedev.unattributed),
                         ("project", 1, 2, 0))

    def test_replacing_build_limits_keeps_the_hana_gpu_reading(self) -> None:
        base = head_reading()
        gpu = records.GpuTestSlots(2, frozenset({"hana"}))
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, gpu_tests=gpu)))
        saved = limits_view.Background(frozenset(), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        metric = shown.natedev_hana_gpu
        assert isinstance(metric, limits_view.Metric)

        copied = replace(shown, lane_read_at=1.0)
        self.assertIs(copied.natedev_hana_gpu, metric)
        payload = cast(dict[str, object], snapshot_codec.snapshot_value(copied))
        self.assertEqual(payload["natedev_hana_gpu"], snapshot_codec.snapshot_value(metric))

        empty = limits_view.BuildLimits(shown.natedev, shown.mac, shown.aws, (), False, {},
                                       natedev_hana_gpu=None)
        payload = cast(dict[str, object], snapshot_codec.snapshot_value(replace(empty)))
        self.assertIsNone(payload["natedev_hana_gpu"])

    def test_an_unreadable_repository_list_keeps_the_hana_gpu_row(self) -> None:
        reading = head_reading()
        gpu = records.GpuTestSlots(2, frozenset({"hana"}))
        reservation: records.Reservation = {**fixture_reservation(101, 0, step="test"), "repo": "hana"}
        reading = replace(reading, explanation=replace(reading.explanation,
            policy=replace(reading.explanation.policy, gpu_tests=gpu),
            local_occupancy=records.LocalAdmissionOccupancy((reservation,), {})))
        saved = limits_view.Background(limits_view.ReadingState.UNAVAILABLE, limits_view.Metric("money", None, None),
            hana_gpu=limits_view.HanaGpuCapacity(target_config.CappedLane(4), limits_view.HanaGpuClaims(2, 1)))
        mac = limits_view.MacReading(limits={"hana": 1}, claims_readable=True, lanes_readable=True)
        settings = {"natedev": {limits_view.HANA_GPU_TESTS:
            limits_view.LaneSetting("lanes.natedev.hana.gpu_tests", "2", "0", None)},
            "aws": {limits_view.HANA_GPU_TESTS:
                limits_view.LaneSetting("lanes.hana-gpu.hana.gpu_tests", "4", "0", None)}}
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC, mac=mac, settings=settings)
        self.assertEqual(shown.repositories, ())
        self.assertTrue(shown.repositories_unavailable)
        assert shown.natedev_hana_gpu is not None and shown.aws_hana_gpu is not None
        self.assertEqual((shown.natedev_hana_gpu.used, shown.natedev_hana_gpu.limit), (1, 2))
        self.assertEqual((shown.aws_hana_gpu.used, shown.aws_hana_gpu.limit), (1, 4))
        html = test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return $('build-limits-content').innerHTML;
        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True)
        assert isinstance(html, str)
        self.assertIn('<p class="build-limit-note">Not available</p>', html)
        table = ElementTree.fromstring(f"<root>{html}</root>")
        row, = table.findall(".//tbody/tr")
        self.assertEqual(row.findtext("th"), "hana GPU tests")
        for machine, limit in (("natedev", "2"), ("aws", "4")):
            cell = row.find(f"td[@data-tip='limit:gpu:{machine}:hana GPU tests']")
            assert cell is not None
            self.assertEqual(cell.findtext(".//span[@class='build-limit-value']"), limit)
            self.assertEqual(len(cell.findall(".//button")), 2)
            self.assertEqual(cell.findall(".//button[@disabled]"), [])

    def test_hana_cpu_claims_count_in_the_aws_heading_without_a_repository_row(self) -> None:
        reading = head_reading()
        capacity = limits_view.HanaCapacity(self.hana_origin, 2, 1)
        saved = limits_view.Background(limits_view.ReadingState.UNAVAILABLE,
            limits_view.Metric("money", None, None), hana=(capacity,),
            hana_gpu=limits_view.HanaGpuCapacity(target_config.CappedLane(4), limits_view.HanaGpuClaims(2, 2)))

        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        self.assertEqual(shown.repositories, ())
        self.assertEqual(shown.aws.unattributed, 1)
        assert shown.aws_hana_gpu is not None
        self.assertEqual(shown.aws_hana_gpu.used, 2)
        html = test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return $('build-limits-content').innerHTML;
        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True)
        assert isinstance(html, str)
        table = ElementTree.fromstring(f"<root>{html}</root>")
        aws = next(cell for cell in table.findall(".//thead/tr/th") if cell.find("span[@data-machine='aws']") is not None)
        self.assertIn("1 other running", "".join(aws.itertext()))

        aliases = replace(saved, hana=(capacity, replace(capacity, limit=3)))
        self.assertEqual(limits_view.build_limits(reading, (), (), {}, {}, aliases, UTC).aws.unattributed, 1)

        available = replace(saved, repository_keys=frozenset({"hana"}))
        shown = limits_view.build_limits(reading, (), (), {}, {}, available, UTC)
        row, = shown.repositories
        self.assertEqual((row.aws.used, shown.aws.unattributed), (1, 0))

    def test_a_gate_with_one_remote_target_waits_under_that_machine(self) -> None:
        base = head_reading()
        guest = replace(base.view.waiting[0], route=target_config.ANY_ELIGIBLE_TARGET,
            project="claude_commands", reason=records.MachineChoiceWait(), placement_targets=("mac-linux",))
        cloud = replace(guest, pid=guest.pid + 1, placement_targets=("claude-aws",),
            placement_candidates=(placement.CandidateEligibility(placement.PlacementDestination(
                "scaler", "claude-aws", "aws", claim_state.WHOLE_MAC), placement.TemporaryExclusion("busy")),))
        waits = (limits_view.VisibleWait(queue_view.WaitingBuild(1, guest), "Guest gate"),
                 limits_view.VisibleWait(queue_view.WaitingBuild(2, cloud), "AWS gate"))
        saved = limits_view.Background(frozenset({"https://example.invalid/team/claude_commands"}),
                                      limits_view.Metric("money", None, None))
        mac = limits_view.MacReading(limits={"claude_commands": 1}, claims_readable=True)
        shown = limits_view.build_limits(base, (), waits, {}, {}, saved, UTC, mac=mac)
        row = next(item for item in shown.repositories if item.name == "claude_commands")
        words = limits_view.wait_words(guest.reason).one
        self.assertEqual(wait_names(shown.unplaced), {})
        self.assertEqual(wait_names(row.mac_linux.waits), {words: ["Guest gate"]})
        self.assertEqual(wait_names(row.aws.waits), {words: ["AWS gate"]})
        self.assertEqual(wait_names(row.natedev.waits), {})
        rendered, guest_tip, mac_tip = cast(list[str], test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return [$('build-limits-content').innerHTML,
                pageTooltipHtml('limit:cell:mac_linux:claude_commands', data),
                pageTooltipHtml('limit:cell:mac:claude_commands', data)];
        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True))
        table = ElementTree.fromstring(f"<root>{rendered}</root>")
        for name, tooltip in (("mac-linux", guest_tip), ("mac", mac_tip)):
            with self.subTest(machine=name):
                self.assertEqual(table.findtext(f".//thead/tr/th/span[@data-machine='{name}']"), name)
                self.assertEqual(ElementTree.fromstring(tooltip).findtext("dd[@class='title']"), name)
        self.assertIn("Guest gate", guest_tip)

    def test_a_scaler_candidate_sets_the_shared_limit_without_moving_wait_marks(self) -> None:
        base = head_reading()
        scaler = placement.PlacementDestination("scaler", "claude-aws", "aws", claim_state.WHOLE_MAC)
        guest = placement.PlacementDestination("mac", "mac-linux", "mac", claim_state.WHOLE_MAC)
        step = replace(base.view.waiting[0], route=target_config.PinnedTarget("mac-linux"),
            project="cargo-liner", reason=records.MachineChoiceWait(), placement_targets=("mac-linux", "claude-aws"))
        saved = limits_view.Background(frozenset({"cargo-liner"}), limits_view.Metric("money", None, None),
                                       cloud_slots=target_config.CappedLane(8), hana=())
        for eligibility, expected in ((placement.TemporaryExclusion("busy"), True),
                                      (placement.FixedExclusion("not configured"), False)):
            with self.subTest(eligibility=eligibility):
                candidates = (placement.CandidateEligibility(guest, placement.AllowedHost()),
                              placement.CandidateEligibility(scaler, eligibility))
                waiting = replace(step, placement_candidates=candidates)
                waits = (limits_view.VisibleWait(queue_view.WaitingBuild(1, waiting), "Guest gate"),)
                shown = limits_view.build_limits(base, (), waits, {}, {}, saved, UTC)
                row = next(item for item in shown.repositories if item.name == "cargo-liner")
                self.assertEqual("cargo-liner" in shown.shared_aws_gate_repositories, expected)
                self.assertEqual(row.aws.limit, None if expected else 0)
                self.assertEqual(wait_names(row.mac_linux.waits), {
                    limits_view.wait_words(waiting.reason).one: ["Guest gate"]})
                self.assertEqual(row.aws.waits, {})

    def test_a_running_scaler_assignment_uses_the_shared_gate_limit(self) -> None:
        base = head_reading()
        destination = placement.PlacementDestination("scaler", "claude-aws", "aws", claim_state.WHOLE_MAC)
        step = records.RunningStep("liner", "liner", "gate", "/fixture/cargo-liner", 0,
            records.RemoteMemoryUnavailable("remote"), pid=51, started_at=1, assignment_host="aws",
            placement_candidates=(placement.CandidateEligibility(destination, placement.AllowedHost()),))
        running = records.ExplainedRunningStep(step, records.AdmissionTimeNotRecorded(), 0, 0, 0, owner="liner")
        base = replace(base, explanation=replace(base.explanation, running=(running, running)))
        saved = limits_view.Background(frozenset({"claude_commands", "https://example.invalid/team/cargo-liner"}),
            limits_view.Metric("money", None, None),
            cloud_slots=target_config.CappedLane(8),
            hana=(), origins=limits_view.Origins(resolved={step.folder: "https://example.invalid/team/cargo-liner"}))
        shown = limits_view.build_limits(base, (), (), {}, {}, saved, UTC)
        row = next(row for row in shown.repositories if row.name == "cargo-liner")
        self.assertEqual(row.aws.used, 1)
        self.assertEqual(shown.shared_aws_gate_repositories, {"claude_commands", "cargo-liner"})
        self.assertIn(step.folder, {checkout.folder for checkout in limits_view.active_checkouts(base)})

    def test_aws_run_matches_the_repository_with_no_main_checkout(self) -> None:
        base = cloud_reading(head_reading())
        folder = "/fixture/hana-worktree"
        run = replace(base.cloud[0], identity=replace(base.cloud[0].identity, folder=folder),
                      wait=records.ReadyForAdmission())
        reading = replace(base, cloud=(run,), cloud_slots_used=1)
        saved = limits_view.Background(frozenset({"hana"}), limits_view.Metric("money", None, None),
            hana=(), origins=limits_view.Origins(resolved={folder: self.hana_origin}))
        shown = limits_view.build_limits(reading, (), (), {run.owner: "Hana gate"}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual((row.name, row.aws.used, row.aws.runs), ("hana", 1, ["Hana gate"]))
        self.assertEqual(shown.aws.shared[0].used, 1)

    def test_a_gate_in_a_worktree_lane_does_not_count_against_the_main_lane(self) -> None:
        base = head_reading()
        origin = "https://example.invalid/team/cargo-liner"
        gate: records.Reservation = {**fixture_reservation(101, 0, step="gate"),
                                     "repo": "cargo-liner", "repo_identity": origin}
        clone: records.Reservation = {**fixture_reservation(102, 0, step="gate"),
                                      "repo": "cargo-liner-port", "repo_identity": origin}
        policy = records.RepositoryRunLimits({"natedev.cargo-liner": 1, "natedev.cargo-liner-port": None})
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, repository_runs=policy),
            local_occupancy=records.LocalAdmissionOccupancy((gate, clone, clone), {})))
        saved = limits_view.Background(frozenset({origin}), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual((row.natedev.used, row.natedev.limit, row.natedev.other_used), (1, 1, 0))
        self.assertEqual(shown.natedev.unattributed, 1)
        self.assertFalse(any("cargo-liner" in meter.label for meter in shown.natedev.shared))

    def test_a_check_outside_the_repository_lane_counts_in_the_machine_heading(self) -> None:
        base = head_reading()
        reservation: records.Reservation = {**fixture_reservation(101, 0, step="check"), "repo": "project"}
        policy = records.RepositoryRunLimits({"natedev.project": 2}, configured=True)
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, repository_runs=policy),
            local_occupancy=records.LocalAdmissionOccupancy((reservation,), {})))
        saved = limits_view.Background(frozenset({"project"}), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual((row.natedev.used, row.natedev.other_used, shown.natedev.unattributed), (0, 0, 1))

    def test_an_unlisted_capped_lane_counts_in_the_machine_heading(self) -> None:
        base = head_reading()
        reservation: records.Reservation = {**fixture_reservation(101, 0, step="gate"), "repo": "unlisted"}
        policy = records.RepositoryRunLimits({"natedev.project": 2, "natedev.unlisted": 1}, configured=True)
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, repository_runs=policy),
            local_occupancy=records.LocalAdmissionOccupancy((reservation,), {})))
        saved = limits_view.Background(frozenset({"project"}), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        self.assertEqual(shown.natedev.unattributed, 1)
        self.assertEqual([metric.label for metric in shown.natedev.shared], ["memory"])

    def test_a_worktree_lane_wait_counts_in_the_machine_heading(self) -> None:
        base = head_reading()
        policy = records.RepositoryRunLimits(
            {"natedev.cargo-liner": 2, "natedev.cargo-liner-port": 1}, configured=True)
        reason = records.RunLimitWait(1, 1, "cargo-liner-port", "natedev")
        step = replace(base.view.waiting[0], project="cargo-liner-port", reason=reason)
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, repository_runs=policy)))
        saved = limits_view.Background(frozenset({"cargo-liner"}), limits_view.Metric("money", None, None),
            origins=limits_view.Origins(resolved={step.folder: "https://example.invalid/team/cargo-liner"}))
        waits = (limits_view.VisibleWait(queue_view.WaitingBuild(1, step), "Worktree wait"),)
        shown = limits_view.build_limits(reading, (), waits, {}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual(row.natedev.waits, {})
        self.assertEqual(wait_names(shown.natedev.waits), {limits_view.wait_words(reason).one: ["Worktree wait"]})

    def test_hana_gpu_waits_stay_on_the_gpu_row_without_the_repository_list(self) -> None:
        base = head_reading()
        gpu = records.GpuTestSlots(2, frozenset({"hana"}))
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, gpu_tests=gpu)))
        reason = records.GpuSlotWait(2, 2)
        local = replace(base.view.waiting[0], project="hana", step="nextest", reason=reason)
        remote = replace(local, pid=local.pid + 1, route=target_config.PinnedTarget("hana-gpu"))
        waits = (limits_view.VisibleWait(queue_view.WaitingBuild(1, local), "Local test"),
                 limits_view.VisibleWait(queue_view.WaitingBuild(2, remote), "AWS test"))
        saved = limits_view.Background(limits_view.ReadingState.UNAVAILABLE, limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), waits, {}, {}, saved, UTC)
        assert shown.natedev_hana_gpu is not None and shown.aws_hana_gpu is not None
        words = limits_view.wait_words(reason).one
        self.assertEqual(wait_names(shown.natedev_hana_gpu.waits), {words: ["Local test"]})
        self.assertEqual(wait_names(shown.aws_hana_gpu.waits), {words: ["AWS test"]})
        self.assertEqual((shown.natedev.waits, shown.aws.waits, shown.unplaced), ({}, {}, {}))

    def test_an_unrelated_check_keeps_the_hana_gpu_count(self) -> None:
        base = head_reading()
        gpu = records.GpuTestSlots(2, frozenset({"hana"}))
        gate: records.Reservation = {**fixture_reservation(103, 0, step="gate"),
                                     "repo": "hana", "repo_identity": self.hana_origin}
        fork: records.Reservation = {**fixture_reservation(104, 0, step="check"),
                                     "repo": "hana", "repo_identity": "https://fork.invalid/team/hana"}
        reading = replace(base, explanation=replace(base.explanation,
            policy=replace(base.explanation.policy, gpu_tests=gpu),
            local_occupancy=records.LocalAdmissionOccupancy((gate, fork), {})))
        saved = limits_view.Background(frozenset({self.hana_origin}), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        row, = shown.repositories
        assert row.natedev.gpu is not None
        self.assertEqual((row.natedev.gpu.used, row.natedev.gpu.limit), (1, 2))
        self.assertEqual(shown.natedev.unattributed, 1)
        self.assertFalse(any(meter.label == "gpu" for meter in shown.natedev.shared))

    def test_an_unlisted_aws_run_shows_in_the_machine_heading(self) -> None:
        base = cloud_reading(head_reading())
        folder = "/fixture/unlisted"
        run = replace(base.cloud[0], identity=replace(base.cloud[0].identity, folder=folder),
                      wait=records.ReadyForAdmission())
        waiting = replace(base.cloud[1], wait=wire.CloudSlotWait(1, 2, ReservedCloudSlot()))
        reading = replace(base, cloud=(run, waiting), cloud_slots_used=2)
        saved = limits_view.Background(frozenset({"hana"}), limits_view.Metric("money", None, None), hana=(),
            origins=limits_view.Origins(resolved={folder: "https://example.invalid/team/unlisted"}))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        self.assertEqual([row.name for row in shown.repositories], ["hana"])
        self.assertEqual((shown.aws.unattributed, shown.aws.shared[0].used), (1, 2))
        html = test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return $('build-limits-content').innerHTML;
        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True)
        assert isinstance(html, str)
        table = ElementTree.fromstring(f"<root>{html}</root>")
        heading = next(cell for cell in table.findall(".//thead/tr/th") if cell.find("span[@data-machine='aws']") is not None)
        self.assertIn("1 other running", "".join(heading.itertext()))

    def test_aws_gpu_tests_show_their_configured_lane_limit(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory})):
            root = Path(directory)
            _ = write_config_fixture(root / "cloud_gate.conf")
            for value, limit, policy in (
                ("4", 4, limits_view.CellPolicy.CONFIGURED),
                ("0", 0, limits_view.CellPolicy.CONFIGURED),
                ("unlimited", None, limits_view.CellPolicy.NO_LIMIT),
            ):
                with self.subTest(value=value):
                    _ = write_config_fixture(root / "build_targets.conf",
                        "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n" +
                        f"lanes.hana-gpu.hana=7\nlanes.hana-gpu.hana.gpu_tests={value}\n")
                    routes = limits_view.aws_routes()
                    saved = limits_view.background(frozenset({"claude_commands", "hana"}),
                        limits_view.Metric("money", None, None),
                        target_config.ClosedLane(),
                        routes, {}, limits_view.Origins())
                    shown = limits_view.build_limits(head_reading(), (), (), {}, {}, saved, UTC)
                    gpu = shown.aws_hana_gpu
                    assert gpu is not None
                    self.assertEqual(gpu.limit, limit)
                    self.assertEqual(gpu.policy, policy)

    def test_aws_gpu_lane_counts_only_gpu_test_claims(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory})):
            root = Path(directory)
            _ = write_config_fixture(root / "cloud_gate.conf")
            _ = write_config_fixture(root / "build_targets.conf",
                "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n"
                + "lanes.hana-gpu.hana=7\nlanes.hana-gpu.hana.gpu_tests=4\n")
            paths = claim_state.state_paths("hana-gpu")
            paths.directory.mkdir()
            paths.lock.touch()
            claims: list[claim_state.HeldClaim] = []
            for index, job in enumerate(("Hana GPU clippy", "Hana GPU standard Spot test", "Hana GPU test",
                                         "Hana GPU final")):
                record: claim_state.RemoteJobClaim = {"claim_id": str(index), "episode": str(index),
                    "attempt": str(index), "remote_host": "fixture-host", "submitting_session": "", "pid": 5,
                    "proc_start": "start", "what": job, "since": "", "worktree": directory}
                claims.append(claim_state.HeldClaim(claim_state.WHOLE_MAC, root / f"{index}.json", record))
            for current, expected in ((claims, 2), (claims[:2], 0)):
                with (self.subTest(expected=expected), mock.patch.object(claim_state, "read_claims", return_value=current),
                      mock.patch.object(process_start, "process_start", return_value=process_start.Started("start"))):
                    routes = limits_view.aws_routes()
                    saved = limits_view.background(frozenset(), limits_view.Metric("money", None, None),
                        target_config.ClosedLane(),
                        routes, {}, limits_view.Origins())
                    shown = limits_view.build_limits(head_reading(), (), (), {}, {}, saved, UTC)
                    assert shown.aws_hana_gpu is not None
                    self.assertEqual(shown.aws_hana_gpu.used, expected)
                    self.assertEqual(shown.aws.state, limits_view.PAGE_WORDS["in_use"])

    def test_aws_gpu_lane_counts_claims_that_still_need_a_slot(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory})):
            root = Path(directory)
            _ = write_config_fixture(root / "cloud_gate.conf")
            _ = write_config_fixture(root / "build_targets.conf",
                "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n"
                + "lanes.hana-gpu.hana=7\nlanes.hana-gpu.hana.gpu_tests=4\n")
            paths = claim_state.state_paths("hana-gpu")
            paths.directory.mkdir()
            paths.lock.touch()
            owners: dict[int, process_start.ProcessStart] = {
                1: process_start.Started("start"), 2: process_start.Gone(), 3: process_start.Gone(),
                4: process_start.Gone(), 5: process_start.Unreadable("fixture read failed"),
            }
            claims: list[claim_state.HeldClaim] = []
            for pid in owners:
                claim_id = f"{pid:032x}"
                record: claim_state.RemoteJobClaim = {"claim_id": claim_id, "episode": claim_id,
                    "attempt": claim_id, "remote_host": "fixture-host", "submitting_session": "", "pid": pid,
                    "proc_start": "start", "what": "Hana GPU test", "since": "", "worktree": directory,
                    "cleanup_pending": pid in (3, 4, 5)}
                path = root / f"{pid}.json"
                path.touch()
                claims.append(claim_state.HeldClaim(claim_state.WHOLE_MAC, path, record))
            with (mock.patch.object(claim_state, "read_claims", return_value=tuple(claims)),
                  mock.patch.object(process_start, "process_start", side_effect=owners.__getitem__),
                  mock.patch.object(gpu_size_trial, "assigned_gpu_cleanup_confirmed",
                                    side_effect=[True, False, True, False]) as cleanup):
                routes = limits_view.aws_routes()
                self.assertTrue(all(claim.path.exists() for claim in claims))
                with claim_state.locked(paths.lock):
                    kept = gpu_size_trial.live_gpu_claims(paths)
            self.assertEqual(cleanup.call_args_list,
                             [mock.call(f"{pid:032x}", holder_ended=True) for pid in (3, 4, 3, 4)])
            self.assertEqual([claim.record["pid"] for claim in kept], [1, 4, 5])
            assert isinstance(routes, limits_view.AwsRoutes)
            assert isinstance(routes.gpu, limits_view.HanaGpuCapacity)
            self.assertEqual(routes.gpu.claims, limits_view.HanaGpuClaims(len(kept), len(kept)))

    def test_aws_gpu_lane_counts_zero_without_creating_provider_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory}):
                _ = write_config_fixture(root / "cloud_gate.conf")
                _ = write_config_fixture(root / "build_targets.conf",
                    "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n"
                    + "lanes.hana-gpu.hana=7\nlanes.hana-gpu.hana.gpu_tests=4\n")
                paths = claim_state.state_paths("hana-gpu")
                self.assertFalse(paths.directory.exists())
                routes = limits_view.aws_routes()
                self.assertFalse(paths.directory.exists())

            assert isinstance(routes, limits_view.AwsRoutes)
            assert isinstance(routes.gpu, limits_view.HanaGpuCapacity)
            self.assertEqual(routes.gpu.claims, limits_view.HanaGpuClaims(0, 0))

    def test_aws_gpu_lane_reads_cleanup_under_the_claim_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory}):
                _ = write_config_fixture(root / "cloud_gate.conf")
                _ = write_config_fixture(root / "build_targets.conf",
                    "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n"
                    + "lanes.hana-gpu.hana=7\nlanes.hana-gpu.hana.gpu_tests=1\n")
                paths = claim_state.state_paths("hana-gpu")
                claim_id = "a" * 32
                record: claim_state.RemoteJobClaim = {"claim_id": claim_id, "episode": "episode", "attempt": "attempt",
                    "remote_host": "fixture-host", "submitting_session": "", "pid": 5, "proc_start": "start",
                    "what": "Hana GPU test", "since": "2026-12-04T00:00:00+00:00", "worktree": directory}
                with (mock.patch.object(process_start, "process_start", return_value=process_start.Gone()),
                      mock.patch.object(gpu_size_trial, "assigned_gpu_cleanup_confirmed", return_value=False)):
                    with claim_state.locked(paths.lock):
                        gpu_size_trial.write_json(paths.run, record)
                        during_update = limits_view.aws_routes()
                        gpu_size_trial.write_json(paths.run, dict(record, cleanup_pending=True))
                    with claim_state.shared_lock(paths.lock):
                        after_update = limits_view.aws_routes()
                    with claim_state.locked(paths.lock):
                        kept, = gpu_size_trial.live_gpu_claims(paths)

                self.assertEqual(kept.record["claim_id"], claim_id)
                assert isinstance(during_update, limits_view.AwsRoutes)
                assert isinstance(during_update.gpu, limits_view.HanaGpuCapacity)
                self.assertIs(during_update.gpu.claims, limits_view.ReadingState.UNAVAILABLE)
                saved = limits_view.background(frozenset(), limits_view.Metric("money", None, None),
                                               target_config.ClosedLane(), after_update, {}, limits_view.Origins())
                shown = limits_view.build_limits(head_reading(), (), (), {}, {}, saved, UTC)
                assert shown.aws_hana_gpu is not None
                self.assertEqual(shown.aws_hana_gpu.used, 1)

    def test_cloud_lane_limit_keeps_its_state_through_the_cache(self) -> None:
        cases = (
            ("on", "0", target_config.ClosedLane(), 0, ""),
            ("on", "4", target_config.CappedLane(4), 4, ""),
            ("on", "unlimited", target_config.UnlimitedLane(), None, limits_view.PAGE_WORDS["no_limit"]),
            ("off", "4", limits_view.CloudGateDisabled(), 0, ""),
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CONF_DIR": directory}):
            path = Path(directory) / "build_targets.conf"
            reading = head_reading()
            for enabled, value, expected, count, qualifier in cases:
                with self.subTest(enabled=enabled, value=value):
                    _ = write_config_fixture(path,
                        f"enabled.claude-aws={enabled}\nlanes.claude-aws.claude_commands={value}\n")
                    refresh = limits_view.LimitsRefresh(10, 10)
                    result: Future[limits_view.SourceSample[limits_view.CloudGateLimit]] = Future()
                    refresh.cloud_slots.refresh(result, limits_view.read_cloud_slots, 1, None)
                    refresh.cloud_slots.pending = result
                    with mock.patch.object(Thread, "start"):
                        saved = refresh.current(reading, 1, 1)
                    self.assertEqual(saved.cloud_slots, expected)
                    shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
                    metric = next(metric for metric in shown.aws.shared if metric.label == "cloud")
                    self.assertEqual((metric.limit, metric.qualifier), (count, qualifier))

    def test_aws_parent_closures_override_configured_and_saved_values(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.dict(os.environ, {"CONF_DIR": directory, "BUILD_TARGETS_STATE_DIR": directory})):
            root = Path(directory)
            _ = write_config_fixture(root / "cloud_gate.conf")
            for enabled, total in (("off", 7), ("on", 0)):
                with self.subTest(enabled=enabled, total=total):
                    _ = write_config_fixture(root / "build_targets.conf",
                        "targets=hana-gpu\npinned_targets=hana-gpu\nenabled.claude-aws=off\n"
                        + f"enabled.hana-gpu={enabled}\nlanes.hana-gpu.hana={total}\n"
                        + "lanes.hana-gpu.hana.gpu_tests=4\nlanes.claude-aws.claude_commands=8\n")
                    routes = limits_view.aws_routes()
                    saved = limits_view.background(frozenset({"claude_commands", "hana"}),
                        limits_view.Metric("money", None, None),
                        limits_view.read_cloud_slots(), routes, {}, limits_view.Origins())
                    reading = replace(cloud_reading(head_reading()), cloud_slots=8)
                    shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC,
                        settings=limits_view.lane_settings(conf.read("build_targets")))
                    cloud = next(metric for metric in shown.aws.shared if metric.label == "cloud")
                    self.assertEqual(cloud.limit, 0)
                    configured, cached, tips = cast(tuple[str, str, list[str]],
                        test_memory_hover.MemoryHoverTests().page_expression("""(() => {
                            const limits = data.build_limits;
                            renderBuildLimits(limits);
                            const configured = $('build-limits-content').innerHTML;
                            laneSaves.set('aws:hana GPU tests', {value:'6', at:1});
                            laneSaves.set('aws:claude_commands', {value:'9', at:1});
                            renderBuildLimits(limits);
                            const tips = [['limit:gpu:aws:hana GPU tests', 'Limit'],
                              ['limit:cell:aws:claude_commands', 'Shared AWS gate limit']]
                              .map(([key, label]) => limitTooltipRows(key, limits).find(row => row.label === label).value);
                            return [configured, $('build-limits-content').innerHTML, tips];
                        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True))
                    for html in (configured, cached):
                        table = ElementTree.fromstring(f"<root>{html}</root>")
                        for key in ("limit:gpu:aws:hana GPU tests", "limit:cell:aws:claude_commands"):
                            cell = table.find(f".//td[@data-tip='{key}']")
                            assert cell is not None
                            with self.subTest(key=key, cached=html == cached):
                                self.assertEqual(cell.findtext(".//span[@class='build-limit-value']"), "0")
                                self.assertEqual(len(cell.findall(".//button[@disabled]")), 2)
                    self.assertEqual(tips, ["0", "0"])

    def configure_hana(self, fixture: AdmissionFixture, *, maximum: int = 2) -> None:
        _ = write_config_fixture(fixture.root / "build_targets.conf",
            f"lanes.natedev.hana={maximum}\nlanes.natedev.hana.gpu_tests=2\nlanes.exempt_unit=natemerge\n")

    def hana_request(self, fixture: AdmissionFixture, step: str = "gate") -> wire.AdmitRequest:
        request = fixture.request(need=0, step=step)
        return replace(request, profile=replace(request.profile, repo="hana",
            repository=records.RepositoryIdentity(self.hana_origin, "hana")))

    def hana_cell(self, reading: records.QueueRead) -> limits_view.Cell:
        saved = limits_view.Background(frozenset({self.hana_origin}), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        return next(row.natedev for row in shown.repositories if row.name == "hana")

    def test_counts_include_starts_granted_in_the_published_pass(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture)
            verify = self.hana_request(fixture, "test")
            verify = replace(verify, identity=replace(verify.identity, verify=records.VerifyCall("test", "verify test", 1, 1)))
            _ = only_admitted(fixture.server.handle_request(verify))
            fixture.allow_next_start()
            grant = only_admitted(fixture.server.handle_request(self.hana_request(fixture)))
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            reply = wire.parse_reply(wire.encode_reply(reply))
            assert isinstance(reply, wire.ViewReply)
            self.assertNotIn(grant.reservation,
                [row.get("reservation_id") for row in reply.reading.explanation.decided_from.reservations])
            cell = self.hana_cell(reply.reading)
            self.assertEqual((cell.used, cell.limit, cell.verify_used), (2, 2, 1))
            self.assertEqual(cell.gpu, limits_view.Metric("gpu", 2, 2))

    def test_one_build_with_a_gate_and_a_verify_slot_counts_once(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture, maximum=1)
            verify = self.hana_request(fixture, "test")
            verify = replace(verify, identity=replace(verify.identity, verify=records.VerifyCall("test", "verify test", 1, 1)))
            _ = only_admitted(fixture.server.handle_request(verify))
            fixture.allow_next_start()
            gate_request = self.hana_request(fixture)
            gate_request = replace(gate_request, run=wire.RunIdentity(verify.owner.pid, verify.owner.start_time))
            _ = only_admitted(fixture.server.handle_request(gate_request))
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            cell = self.hana_cell(reply.reading)
            self.assertEqual((cell.used, cell.limit, cell.verify_used), (1, 1, 1))
            self.assertEqual(cell.gpu, limits_view.Metric("gpu", 2, 2))

    def test_release_refresh_does_not_count_a_recomputed_start(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture)
            request = self.hana_request(fixture)
            grant = only_admitted(fixture.server.handle_request(request))
            before, = fixture.server.handle_request(wire.ViewRequest())
            fixture.release(grant)
            self.assertEqual(fixture.server.handle_request(wire.ViewRequest()), [before])
            _ = fixture.run_pass()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            reading = reply.reading
            self.assertIsInstance(reading.explanation.head, records.NoWaiter)
            self.assertEqual(reading.explanation.decided_from.reservations, ())
            cell = self.hana_cell(reading)
            self.assertEqual((cell.used, cell.limit), (0, 2))
            self.assertEqual(cell.gpu, limits_view.Metric("gpu", 0, 2))

    def test_counts_stay_with_the_reply_after_release_and_replacement(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture)
            released = only_admitted(fixture.server.handle_request(self.hana_request(fixture)))
            fixture.allow_next_start()
            retained = only_admitted(fixture.server.handle_request(self.hana_request(fixture)))
            third = self.hana_request(fixture)
            wait, = fixture.server.handle_request(third)
            self.assertIsInstance(wait, wire.Wait)
            before, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(before, wire.ViewReply)
            fixture.release(released)
            fixture.allow_next_start()
            _ = fixture.run_pass()
            after, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(after, wire.ViewReply)
            replacement = fixture.server.reservations[third.episode].reservation_id
            for reply, expected in ((before, released.reservation), (after, replacement)):
                occupancy = reply.reading.explanation.local_occupancy
                assert occupancy is not None
                self.assertEqual({row.get("reservation_id") for row in occupancy.reservations},
                                 {expected, retained.reservation})
                cell = self.hana_cell(reply.reading)
                self.assertEqual((cell.used, cell.limit), (2, 2))
                self.assertEqual(cell.gpu, limits_view.Metric("gpu", 2, 2))

    def test_two_gate_steps_share_the_build_owner_from_admission(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture)
            run = fixture.run_owner()
            _ = (fixture.proc.path / str(run.pid) / "environ").write_bytes(
                f"BUILDLOG_RUN={run.pid}:{run.start_time}\0".encode())
            for step in ("gate", "test-affected"):
                request = self.hana_request(fixture, step)
                write_process(fixture.proc.path, request.owner.pid, parent=run.pid, start=request.owner.start_time)
                _ = only_admitted(fixture.server.handle_request(request))
                fixture.allow_next_start()
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            cell = self.hana_cell(reply.reading)
            self.assertEqual((cell.used, cell.limit), (1, 2))
            self.assertEqual(cell.gpu, limits_view.Metric("gpu", 2, 2))

    def test_new_grant_keeps_the_waiter_build_owner_after_reparenting(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture, maximum=1)
            run = fixture.run_owner()
            _ = (fixture.proc.path / str(run.pid) / "environ").write_bytes(
                f"BUILDLOG_RUN={run.pid}:{run.start_time}\0".encode())
            first = self.hana_request(fixture)
            write_process(fixture.proc.path, first.owner.pid, parent=run.pid, start=first.owner.start_time)
            _ = only_admitted(fixture.server.handle_request(first))
            fixture.allow_next_start()
            fixture.hold_starts()
            second = self.hana_request(fixture, "test-affected")
            write_process(fixture.proc.path, second.owner.pid, parent=run.pid, start=second.owner.start_time)
            wait, = fixture.server.handle_request(second)
            self.assertIsInstance(wait, wire.Wait)
            write_process(fixture.proc.path, second.owner.pid, start=second.owner.start_time)
            fixture.free(60 * records.GIB)
            _ = fixture.run_pass()
            self.assertIn(second.episode, fixture.server.reservations)
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            occupancy = reply.reading.explanation.local_occupancy
            assert occupancy is not None
            row = next(row for row in occupancy.reservations if row["pid"] == second.owner.pid)
            build_run = row.get("build_run")
            assert isinstance(build_run, LiveBuildRun)
            self.assertEqual((build_run.pid, build_run.start_time), (run.pid, run.start_time))
            cell = self.hana_cell(reply.reading)
            self.assertEqual((cell.used, cell.limit), (1, 1))
            self.assertEqual(cell.gpu, limits_view.Metric("gpu", 2, 2))

    def test_old_reply_shows_restart_note_without_a_count_or_null(self) -> None:
        with AdmissionFixture() as fixture:
            self.configure_hana(fixture)
            _ = only_admitted(fixture.server.handle_request(self.hana_request(fixture)))
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
        message = cast(dict[str, object], json.loads(wire.encode_reply(reply)))
        data = cast(dict[str, object], message["data"])
        reading = cast(dict[str, object], data["reading"])
        explanation = cast(dict[str, object], reading["explanation"])
        del explanation["local_occupancy"]
        old = wire.parse_reply(json.dumps(message))
        assert isinstance(old, wire.ViewReply)
        cell = self.hana_cell(old.reading)
        self.assertIsNone(cell.used)
        self.assertEqual(cell.gpu, limits_view.Metric("gpu", None, 2))
        empty = limits_view.MachineLimits("", (), {})
        section = limits_view.BuildLimits(empty, empty, empty,
            (limits_view.RepositoryRow("hana", natedev=cell),), False, {})
        payload = cast(dict[str, object], snapshot_codec.snapshot_value(section))
        self.assertIsNone(payload["natedev_hana_gpu"])
        rendered, tooltip = cast(list[str], test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return [$('build-limits-content').innerHTML, pageTooltipHtml('limit:cell:natedev:hana', data)];
        })()""", {"build_limits": payload}, limits=True))
        self.assertIn("The admission service needs a restart.", tooltip)
        for output in (rendered, tooltip):
            self.assertNotIn("null", output)
            self.assertNotIn("0 of 2", output)
        self.assertNotIn("build-limit-gpu", rendered)

    def test_mac_only_verify_wait_uses_the_machine_that_holds_the_run(self) -> None:
        base = head_reading()
        explanation = base.explanation
        policy = explanation.policy
        base = replace(base, explanation=replace(explanation, policy=replace(policy,
            repository_runs=replace(policy.repository_runs, by_machine_and_repository={"natedev.hana": 2}))))
        reason = records.RunLimitWait(2, 2, "hana", "natedev")
        step = replace(base.view.waiting[0], project="hana", route=target_config.MAC_ONLY, reason=reason,
                       verify=records.VerifyCall("test", "fixture", 1, 1))
        saved = limits_view.Background(frozenset({"hana"}), limits_view.Metric("money", None, None),
            origins=limits_view.Origins(mac_scopes={step.folder: "hana"}))
        wait = limits_view.VisibleWait(queue_view.WaitingBuild(1, step), "Verify")
        shown = limits_view.build_limits(base, (), (wait,), {}, {}, saved, UTC)
        row, = shown.repositories
        self.assertEqual(wait_names(row.natedev.waits), {limits_view.wait_words(reason).one: ["Verify"]})
        self.assertEqual(row.mac.waits, {})
        self.assertEqual(shown.mac.waits, {})

    def test_mac_claim_and_wait_use_the_source_repository_scope(self) -> None:
        base = head_reading()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "hana"
            env = fixture_git_environment(root)
            _ = subprocess.run(["git", "init", "-q", str(source)], env=env, check=True, capture_output=True,
                               timeout=TEST_HANG_GUARD_SECS)
            origin = "https://example.invalid/team/other"
            _ = subprocess.run(["git", "-C", str(source), "remote", "add", "origin", origin], env=env, check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            step = replace(base.view.waiting[0], folder=str(source), project="other", route=target_config.MAC_ONLY)
            reading = replace(base, view=replace(base.view, waiting=(step,)))
            scopes = limits_view.refresh_queue_origins(limits_view.Origins(), limits_view.active_checkouts(reading))
            paths = claim_state.StatePaths(root, "mac", platform="macos")
            scope = claim_state.target_claim_scope(paths, str(source))
        claim = limits_view.MacClaim(scope, 1, "builder")
        mac = limits_view.MacReading((claim,), claims_readable=True)
        saved = limits_view.Background(frozenset({"hana", origin}), limits_view.Metric("money", None, None),
                                       origins=scopes)
        wait = limits_view.VisibleWait(queue_view.WaitingBuild(1, step), "Mac step")
        shown = limits_view.build_limits(reading, (), (wait,), {}, {"builder": "Mac run"}, saved, UTC, mac=mac)
        rows = {row.name: row.mac for row in shown.repositories}
        self.assertEqual((rows["hana"].used, rows["hana"].limit, rows["hana"].runs), (1, 1, ["Mac run"]))
        words = limits_view.wait_words(limits_view.waiting_cause(step))
        self.assertEqual(wait_names(rows["hana"].waits), {words.one: ["Mac step"]})
        self.assertEqual(rows["other"], limits_view.Cell())
        self.assertIn("other", shown.mac.off_repositories)
        self.assertNotIn("hana", shown.mac.off_repositories)
        self.assertEqual(shown.mac.waits, {})

    def test_guest_run_counts_only_against_the_guest_lane(self) -> None:
        started = process_start.process_start(os.getpid())
        assert isinstance(started, process_start.Started)
        scope = claim_state.RepositoryScope("claude_commands")
        claim: claim_state.ProcessBoundClaim = {"claim_id": "mac-linux-guest", "episode": "episode",
            "attempt": "attempt", "submitting_session": "guest", "pid": os.getpid(), "proc_start": started.start,
            "what": "gate", "worktree": "/fixture", "since": "2026-11-22T12:00:00+00:00"}
        snapshot = targets.TargetSnapshot(target_config.SshTarget("mac", "macos", Path("mac.conf")),
            (targets.Free(),), (claim_state.HeldClaim(scope, Path("/guest.json"), claim),), eligibility.NO_BACKOFF)
        with AdmissionFixture():
            mac = limits_view.read_mac(snapshot)
        base = head_reading()
        step = records.RunningStep("guest", "guest", "gate", "/fixture", 0, records.MeasuredMemory(0),
                                   pid=os.getpid(), project="claude_commands", assignment_target="mac-linux")
        saved = limits_view.Background(frozenset({"claude_commands"}), limits_view.Metric("money", None, None),
                                       guest_lanes=1)
        for guest in (step, replace(step, project="", folder="", pid=records.PidNotRecorded())):
            with self.subTest(project=guest.project):
                reading = replace(base, view=replace(base.view, running=(guest,)))
                shown = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC, mac=mac)
                row, = shown.repositories
                self.assertEqual((row.mac.used, row.mac_linux.used), (0, 1))
                assert shown.mac_linux is not None
                self.assertEqual(shown.mac_linux.unattributed, 0)

    def test_mac_rules_use_the_file_stamp_and_claim_counts_refresh(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = directory / "build_targets.conf"
        _ = settings.write_text("enabled.mac=on\nlanes.mac.hana=1\n", encoding="utf-8")
        snapshot = targets.TargetSnapshot(target_config.SshTarget("mac", "macos", directory / "mac.conf"),
                                          (targets.Free(),), (), eligibility.NO_BACKOFF)
        started = process_start.process_start(os.getpid())
        assert isinstance(started, process_start.Started)
        record: claim_state.RemoteJobClaim = {"claim_id": "working", "episode": "episode", "attempt": "attempt",
            "submitting_session": "build", "pid": os.getpid(), "proc_start": started.start, "what": "test",
            "worktree": "relative", "since": "2026-11-22T12:00:00+00:00", "remote_host": "fixture-host"}
        held = claim_state.HeldClaim(claim_state.WHOLE_MAC, directory / "claim.json", record)
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(directory)}),
              mock.patch.object(conf, "read_bytes", wraps=conf.read_bytes) as read):
            first = limits_view.read_mac(snapshot)
            with_claim = limits_view.read_mac(replace(snapshot, claims=(held,)))
            read.assert_called_once_with(settings)
            _ = settings.write_text("enabled.mac=on\nlanes.mac.bevy_brp=1\n", encoding="utf-8")
            changed = limits_view.read_mac(snapshot)
            self.assertEqual(read.call_count, 2)
            settings.unlink()
            unavailable = limits_view.read_mac(snapshot)
            self.assertEqual(read.call_count, 2)
        self.assertEqual((first.limits, first.claims), ({"hana": 1}, ()))
        self.assertEqual(with_claim.limits, first.limits)
        self.assertEqual([claim.working_session for claim in with_claim.claims], ["build"])
        self.assertEqual(changed.limits, {"bevy_brp": 1})
        self.assertIs(unavailable.limits, limits_view.ReadingState.UNAVAILABLE)

    def test_kept_mac_claim_counts_in_the_limit_but_is_not_in_use(self) -> None:
        started = process_start.process_start(os.getpid())
        assert isinstance(started, process_start.Started)
        working: claim_state.RemoteJobClaim = {"claim_id": "working", "episode": "episode", "attempt": "attempt",
            "submitting_session": "build", "pid": os.getpid(), "proc_start": started.start, "what": "test",
            "worktree": "relative", "since": "2026-11-22T12:00:00+00:00", "remote_host": "fixture-host"}
        # The saved owner process is gone, so mac_test keeps the claim for the leftovers of its run.
        kept: claim_state.RemoteJobClaim = {**working, "claim_id": "kept", "proc_start": started.start + "0"}
        self.assertTrue(mac_test.run_is_kept(kept))
        self.assertFalse(mac_test.run_is_kept(working))

        def heading(*records: claim_state.RemoteJobClaim) -> tuple[limits_view.BuildLimits, str]:
            held = tuple(claim_state.HeldClaim(claim_state.WHOLE_MAC, Path(f"/{record['claim_id']}.json"), record)
                         for record in records)
            snapshot = targets.TargetSnapshot(target_config.SshTarget("mac", "macos", Path("mac.conf")),
                                              (targets.Free(),), held, eligibility.NO_BACKOFF)
            with mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": "/nonexistent"}):
                mac = limits_view.read_mac(snapshot)
            # A kept claim has no working session, so it never shows under Running.
            self.assertEqual([claim.working_session for claim in mac.claims],
                             ["" if claim.use is limits_view.MacClaimUse.KEPT else "build" for claim in mac.claims])
            shown = limits_view.build_limits(head_reading(), (), (), {}, {}, background, UTC, mac=mac)
            rendered = test_memory_hover.MemoryHoverTests().page_expression("""(() => {
                renderBuildLimits(data.build_limits);
                return $('build-limits-content').innerHTML;
            })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True)
            assert isinstance(rendered, str)
            mac_heading = ElementTree.fromstring(f"<root>{rendered}</root>").find(".//th[3]")
            assert mac_heading is not None
            return shown, ElementTree.tostring(mac_heading, encoding="unicode")

        background = limits_view.Background(frozenset({"hana"}), limits_view.Metric("money", None, None))
        kept_mark = 'class="build-limit-mark kept"'
        alone, alone_html = heading(kept)
        self.assertEqual((alone.mac.unattributed, alone.mac.unattributed_kept), (1, 1))
        self.assertIn("1 kept (leftover of a stopped run)", alone_html)
        self.assertNotIn("in use", alone_html)
        self.assertNotIn("lucide-loader-circle", alone_html)
        self.assertEqual(alone_html.count(kept_mark), 1)
        both, both_html = heading(working, kept)
        self.assertEqual((both.mac.unattributed, both.mac.unattributed_kept), (2, 1))
        self.assertIn("1 in use · 1 kept (leftover of a stopped run)", both_html)
        self.assertEqual((both_html.count("lucide-loader-circle"), both_html.count(kept_mark)), (1, 1))
        two, two_html = heading(kept, {**kept, "claim_id": "kept-2"})
        self.assertEqual((two.mac.unattributed, two.mac.unattributed_kept), (2, 2))
        self.assertIn("2 kept (leftovers of stopped runs)", two_html)
        self.assertEqual(two_html.count(kept_mark), 2)

        def hana_row(limit: int, *uses: limits_view.MacClaimUse) -> tuple[limits_view.Cell, str, str]:
            claims = tuple(limits_view.MacClaim(claim_state.RepositoryScope("hana"), limit, "", use) for use in uses)
            mac = limits_view.MacReading(claims, {"hana": limit}, claims_readable=True)
            shown = limits_view.build_limits(head_reading(), (), (), {}, {}, background, UTC, mac=mac)
            cell = next(row.mac for row in shown.repositories if row.name == "hana")
            rendered, tooltip = cast(list[str], test_memory_hover.MemoryHoverTests().page_expression("""(() => [
                limitCell(data.build_limits.repositories.find(row => row.name === 'hana').mac, data.build_limits.words, 'mac'),
                pageTooltipHtml('limit:cell:mac:hana', data)])()""",
                {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True))
            return cell, rendered, tooltip

        # A kept claim in a repository row still fills its place in the limit.
        cell, rendered, tooltip = hana_row(1, limits_view.MacClaimUse.KEPT)
        self.assertEqual((cell.used, cell.limit, cell.kept, cell.runs), (1, 1, 1, []))
        self.assertIn('class="build-limit-value" aria-label="mac 1">1</span>', rendered)
        self.assertNotIn("lucide-loader-circle", rendered)
        self.assertEqual(rendered.count(kept_mark), 1)
        self.assertIn("<dt>Places</dt>", tooltip)
        self.assertIn("1 kept (leftover of a stopped run)", tooltip)
        self.assertNotIn("in use", tooltip)

        # Two claims above a limit of 1 leave the row with no limit; the hover still names each kind.
        cell, rendered, tooltip = hana_row(1, limits_view.MacClaimUse.KEPT, limits_view.MacClaimUse.KEPT)
        self.assertEqual((cell.used, cell.limit, cell.kept), (2, None, 2))
        self.assertEqual(rendered.count(kept_mark), 1)
        self.assertIn('data-lane-mark="kept" aria-label="2 kept"', rendered)
        self.assertIn("2 kept (leftovers of stopped runs)", tooltip)

        cell, rendered, tooltip = hana_row(2, limits_view.MacClaimUse.WORKING, limits_view.MacClaimUse.KEPT)
        self.assertEqual((cell.used, cell.limit, cell.kept), (2, 2, 1))
        self.assertIn('class="build-limit-value" aria-label="mac 2">2</span>', rendered)
        self.assertEqual((rendered.count("lucide-loader-circle"), rendered.count(kept_mark)), (1, 1))
        self.assertIn("1 in use · 1 kept (leftover of a stopped run)", tooltip)

    def test_claude_mac_scope_uses_the_claude_commands_row(self) -> None:
        base = head_reading()
        origin = "https://example.invalid/team/claude_commands"
        step = replace(base.view.waiting[0], project="claude_commands", route=target_config.MAC_ONLY)
        saved = limits_view.Background(frozenset({origin}), limits_view.Metric("money", None, None),
            origins=limits_view.Origins(mac_scopes={step.folder: ".claude"}))
        mac = limits_view.MacReading(limits={".claude": 1}, claims_readable=True)
        shown = limits_view.build_limits(base, (), (), {}, {}, saved, UTC, mac=mac)
        row = next(item for item in shown.repositories if item.name == "claude_commands")
        self.assertEqual((row.name, row.mac.used, row.mac.limit), ("claude_commands", 0, 1))
        claim = limits_view.MacClaim(claim_state.RepositoryScope(".claude"), 1, "")
        wait = limits_view.VisibleWait(queue_view.WaitingBuild(1, step), "Mac step")
        shown = limits_view.build_limits(base, (), (wait,), {}, {}, saved, UTC, mac=replace(mac, claims=(claim,)))
        self.assertNotIn(".claude", {item.name for item in shown.repositories})
        row = next(item for item in shown.repositories if item.name == "claude_commands")
        self.assertEqual((row.name, row.mac.used, row.mac.limit), ("claude_commands", 1, 1))
        words = limits_view.wait_words(limits_view.waiting_cause(step))
        self.assertEqual(wait_names(row.mac.waits), {words.one: ["Mac step"]})

    def test_limits_use_real_policy_shapes_and_keep_each_wait_once(self) -> None:
        reading = head_reading()
        now = reading.explanation.now
        primary = "https://example.invalid/team/project"
        hana = "https://example.invalid/team/hana"
        fork = "https://fork.invalid/team/project"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            scratch = root / "scratch"
            copied = root / "copied"
            env = fixture_git_environment(root)

            def git(folder: Path, *args: str) -> None:
                _ = subprocess.run(["git", "-C", str(folder), *args], env=env, check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)

            git(source, "init", "-q")
            git(source, "remote", "add", "origin", "git@example.invalid:team/project.git")
            _ = commit_repository(source, "Fixture", allow_empty=True, env=env)
            git(root, "clone", "-q", "--shared", str(source), str(scratch))
            git(root, "clone", "-q", "--shared", str(scratch), str(copied))
            git(scratch, "remote", "set-url", "origin", fork)
            with mock.patch.object(repository, "output", wraps=repository.output) as git_read:
                origins = limits_view.Origins().refresh((str(scratch),))
                self.assertEqual(origins.resolve("", str(scratch)), fork)
                self.assertEqual(origins.resolve(primary, str(scratch)), primary)
                self.assertEqual(origins.refresh((str(scratch),)), origins)
                self.assertEqual(git_read.call_count, 1)
                git(scratch, "remote", "set-url", "origin", str(source))
                copies = (str(copied), str(scratch))
                origins = origins.refresh(copies)
                self.assertEqual(origins.resolve("", str(copied)), primary)
                self.assertEqual(origins.refresh(copies), origins)
                self.assertEqual(git_read.call_count, 4)
                config = source / ".git" / "config"
                original = config.stat()
                git(source, "remote", "set-url", "origin", fork)
                self.assertNotEqual(config.stat().st_ino, original.st_ino)
                os.utime(config, ns=(original.st_atime_ns, original.st_mtime_ns))
                self.assertEqual(origins.refresh(copies).resolve("", str(copied)), fork)
                self.assertEqual(git_read.call_count, 5)
        hidden_key = "/private/policy-key"
        policy = records.RepositoryRunLimits({
            "natedev.project": 1, f"natedev.{hidden_key}": 2, "natedev.unmatched": 1,
        }, "merge-owner")
        reservations: tuple[records.Reservation, ...] = (
            {**fixture_reservation(101, 0, step="gate"), "repo": "project", "repo_identity": primary, "unit": "regular"},
            {**fixture_reservation(102, 0, step="gate", folder=str(copied)), "repo": "project", "unit": "merge-owner"},
            {**fixture_reservation(103, 0, step="check", folder=str(root / "unknown")), "repo": "scratch"},
        )
        unbound_reservation: records.Reservation = {
            **fixture_reservation(104, 0, step="gate", folder=str(root / "unknown")), "repo": hidden_key,
        }
        explanation = replace(reading.explanation,
            policy=replace(reading.explanation.policy, repository_runs=policy),
            decided_from=replace(reading.explanation.decided_from, build_space=records.BuildSpaceLow(20, 31)),
            local_occupancy=records.LocalAdmissionOccupancy(reservations, {}))
        full = records.RunLimitWait(2, 1, "project", "natedev")
        waiting = (
            records.WaitingStep(1, "", "", "gate", str(copied), now, 0, full),
            records.WaitingStep(2, "", "", "check", "", now, 0, records.BuildSpaceLow(20, 31)),
            records.WaitingStep(3, "", "", "test", "", now, 0, records.NeedsMemory()),
            records.WaitingStep(4, "", "", "check", "", now, 0, records.ReadingUnavailable(),
                                project="hana", route=target_config.PinnedTarget("fixture-aws")),
            records.WaitingStep(5, "", "", "check", str(copied), now, 0, records.ReadyForAdmission(),
                                project="project", route=target_config.MAC_ONLY),
            records.WaitingStep(8, "", "", "test", "", now, 0, records.NeedsMemory()),
            records.WaitingStep(10, "", "", "check", "", now, 0, records.ReadyForAdmission(),
                                route=target_config.PinnedTarget("other-target")),
        )
        unbound_waits = (
            records.WaitingStep(9, "", "", "gate", str(root / "unknown"), now, 0,
                                records.RunLimitWait(1, 2, hidden_key, "natedev")),
            records.WaitingStep(11, "", "", "gate", "", now, 0,
                                records.RunLimitWait(1, 1, "unmatched", "natedev")),
        )
        cloud = tuple(wire.CloudRow(wire.Owner(pid, str(pid)), wire.Identity("", "", "gate", "", ""), wire.CloudPlace("aws"),
            now, 0, NoCloudProgress(), NoCounter(), reason) for pid, reason in (
                (6, wire.CloudSlotWait(1, 4)),
                (7, wire.CloudSlotWait(1, 4, ReservedCloudSlot())),
            ))
        ranked: records.RankedWaiter = {"pid": 1, "start_time": "1", "since": now, "need": 0,
                                        "order": records.NormalOrder()}
        queue = wire.CloudQueueRead(replace(reading.view, waiting=waiting), explanation, [(Path("one"), ranked)],
                                    cloud=cloud, cloud_slots=4, cloud_gate_stale_pushes=1)
        names = {1: "Run limit", 2: "Disk wait", 3: "Memory wait", 4: "AWS target wait", 5: "Mac wait",
                 7: "Unplaced wait"}
        cloud_names = {cloud[0].owner: "Cloud wait", cloud[1].owner: "Starting wait"}

        saved = limits_view.Background(frozenset({primary, hana, "quiet"}),
            limits_view.Metric("money", 2, 5, "USD", "estimate"),
            cloud_slots=target_config.CappedLane(9),
            hana=(limits_view.HanaCapacity(hana, 1, limits_view.ReadingState.OMITTED),),
            aws_targets=frozenset({"fixture-aws"}), origins=replace(origins, mac_scopes={str(copied): "project"}))

        def show(current: wire.CloudQueueRead, background: limits_view.Background = saved) -> limits_view.BuildLimits:
            waits = limits_view.visible_waits(queue_view.QueueModel(current, {}), names, cloud_names)
            return limits_view.build_limits(current, (), waits, cloud_names, {}, background, UTC)

        with mock.patch.object(repository, "output", side_effect=AssertionError("Git read in the feed tick")):
            shown = show(queue)
        self.assertEqual([(row.name, row.quiet) for row in shown.repositories], [
            ("hana", False), ("project", False), ("quiet", True),
        ])
        extra_repositories = frozenset({primary, hana, "aaa", "claude_commands"})
        ordered = limits_view.build_limits(queue, (), limits_view.visible_waits(queue_view.QueueModel(queue, {}), names,
            cloud_names), cloud_names, {}, replace(saved, repository_keys=extra_repositories), UTC)
        self.assertEqual([row.name for row in ordered.repositories], ["claude_commands", "hana", "aaa", "project"])
        self.assertTrue(ordered.repositories[2].quiet)
        self.assertFalse(ordered.repositories[3].quiet)
        hana_row, project_row, quiet = shown.repositories
        cell = project_row.natedev
        self.assertEqual((cell.used, cell.limit, cell.runs, cell.merge_above), (2, 1, ["regular"], ["merge-owner"]))
        self.assertEqual(wait_names(cell.waits), {"1 run waits because the run limit for project on natedev is full.": ["Run limit"]})
        self.assertEqual(quiet.natedev, limits_view.Cell(used=0, policy=limits_view.CellPolicy.NO_LIMIT))
        self.assertEqual(shown.natedev.unattributed, 1)
        self.assertEqual(shown.natedev.waits, {})
        self.assertEqual(shown.mac.waits, {})
        self.assertEqual(wait_names(project_row.mac.waits), {"1 run can start at the queue's next check.": ["Mac wait"]})
        with self.subTest(lane="no natedev lane"):
            check_quiet: records.Reservation = {
                **fixture_reservation(106, 0, step="check"), "repo": "quiet",
                "repo_identity": "https://example.invalid/team/quiet", "unit": "quiet-check",
            }
            running = show(replace(queue, explanation=replace(explanation,
                local_occupancy=records.LocalAdmissionOccupancy((*reservations, check_quiet), {}))))
            self.assertEqual(running.natedev.unattributed, 2)
            known = next(row.natedev for row in running.repositories if row.name == "quiet")
            self.assertEqual((known.used, known.runs), (0, []))
        unbound = show(replace(queue, view=replace(queue.view, waiting=unbound_waits),
            explanation=replace(explanation,
                local_occupancy=records.LocalAdmissionOccupancy((*reservations, unbound_reservation), {}))))
        self.assertEqual(unbound.natedev.unattributed, 2)
        self.assertEqual([metric.label for metric in unbound.natedev.shared], ["memory", "disk"])
        self.assertEqual(wait_names(unbound.natedev.waits), {
            "1 run waits because the repository run limit is full.": ["Run limit"],
            "1 run waits because the run limit for unmatched on natedev is full.": ["Disk wait"],
        })
        self.assertEqual(next(row.natedev.used for row in unbound.repositories if row.name == "project"), 2)
        self.assertEqual((hana_row.aws.used, hana_row.aws.limit), (None, 1))
        disk = next(metric for metric in shown.natedev.shared if metric.label == "disk")
        self.assertEqual(wait_names(disk.waits),
                         {"1 run waits because the build disk has less free space than the queue requires.": ["Disk wait"]})
        self.assertEqual(wait_names(shown.natedev.shared[0].waits),
                         {"1 run needs more free memory to start.": ["Memory wait", ""]})
        self.assertEqual(shown.aws.waits, {})
        self.assertEqual(wait_names(hana_row.aws.waits),
                         {"1 run waits because the queue cannot check whether it can start.": ["AWS target wait"]})
        self.assertEqual(wait_names(shown.unplaced), {"1 run can start at the queue's next check.": ["Unplaced wait"]})
        self.assertEqual((shown.aws.shared[0].used, shown.aws.shared[0].limit,
                          shown.aws.shared[0].reserved_waiting), (1, 4, 1))
        self.assertEqual(wait_names(shown.aws.shared[0].waits), {
            "1 run waits for a place on AWS.": ["Cloud wait"],
            "1 run has a place on AWS and waits for its machine to start.": ["Starting wait"],
        })
        idle = limits_view.build_limits(reading, (), (), {}, {}, saved, UTC)
        self.assertEqual((idle.aws.shared[0].used, idle.aws.shared[0].limit), (0, 9))
        self.assertEqual(idle.aws.state, "")
        self.assertFalse(any(metric.label == "disk" for metric in idle.natedev.shared))
        copy_only = replace(queue,
            view=replace(queue.view, waiting=(replace(waiting[0], reason=replace(full, used=1)), *waiting[1:])),
            explanation=replace(explanation,
                local_occupancy=records.LocalAdmissionOccupancy(reservations[1:2], {})))
        copy_limits = show(copy_only)
        copy_cell = next(row.natedev for row in copy_limits.repositories if row.name == "project")
        self.assertEqual((copy_cell.used, copy_cell.limit, copy_cell.runs), (1, 1, ["merge-owner"]))
        self.assertEqual(copy_cell.waits, cell.waits)
        self.assertEqual(copy_limits.natedev.waits, shown.natedev.waits)
        matching = replace(full, limit=2)
        check: records.Reservation = {**fixture_reservation(105, 0, step="check"), "repo": "project",
                                      "repo_identity": primary, "unit": "check-owner"}
        within_limit = replace(queue,
            view=replace(queue.view, waiting=(replace(waiting[0], reason=matching), *waiting[1:])),
            explanation=replace(explanation,
                local_occupancy=records.LocalAdmissionOccupancy((*reservations, check), {}),
                policy=replace(explanation.policy,
                    repository_runs=records.RepositoryRunLimits({"natedev.project": 2}, "merge-owner"))))
        within = show(within_limit)
        merge_cell = next(row.natedev for row in within.repositories if row.name == "project")
        self.assertEqual(merge_cell.merge_above, [])
        self.assertEqual(merge_cell.runs, ["regular", "merge-owner"])
        self.assertEqual((merge_cell.used, merge_cell.other_used, within.natedev.unattributed), (2, 0, 2))
        gpu = records.GpuTestSlots(2, frozenset({"hana"}))
        verify_wait = records.RunLimitWait(2, 2, "hana", "natedev")
        gpu_runs: tuple[records.Reservation, ...] = tuple(
            {**fixture_reservation(pid, 0, step="test"), "repo": "hana", "repo_identity": hana}
            for pid in (107, 108))
        with_verify = replace(within_limit,
            view=replace(queue.view, waiting=(
                replace(waiting[0], folder="", reason=verify_wait, project="hana"),
                waiting[1],
                replace(waiting[2], reason=records.GpuSlotWait(2, 2)),
                *waiting[3:],
            )),
            ordered=[],
            explanation=replace(within_limit.explanation,
                policy=replace(within_limit.explanation.policy, gpu_tests=gpu,
                    repository_runs=records.RepositoryRunLimits({"natedev.hana": 2})),
                local_occupancy=records.LocalAdmissionOccupancy(gpu_runs, {"hana": frozenset({"501-501", "502-502"})})))
        wait_limits = show(with_verify)
        wait_cell = next(row.natedev for row in wait_limits.repositories if row.name == "hana")
        self.assertEqual((wait_cell.used, wait_cell.limit, wait_cell.verify_used), (2, 2, 2))
        self.assertEqual(wait_cell.runs, [])
        self.assertEqual(wait_names(wait_cell.waits), {
            "1 run waits because the run limit for hana on natedev is full.": ["Run limit"],
        })
        assert wait_cell.gpu is not None
        self.assertEqual((wait_cell.gpu.used, wait_cell.gpu.limit), (2, 2))
        self.assertEqual(wait_names(wait_cell.gpu.waits), {
            "1 run waits because all GPU test places are in use.": ["Memory wait"],
        })
        self.assertTrue(all(metric.label != "gpu" for metric in wait_limits.natedev.shared))
        behind = records.BehindHead("fixture", now, "")
        behind_queue = replace(queue, view=replace(queue.view, waiting=(
            replace(waiting[2], reason=behind), replace(waiting[5], reason=behind), replace(waiting[4], reason=behind),
            replace(waiting[3], reason=behind),
        )))
        for routes, value in ((saved.hana, "0"), (limits_view.ReadingState.UNAVAILABLE, "—")):
            with self.subTest(routes=routes):
                self.check_page(show(behind_queue, replace(saved, hana=routes)), quiet_aws_limit=value)
        self.check_policy_evidence(queue, saved, reservations[0], primary, fork)
        self.check_hana_claim(hana, queue)
        self.check_cache_expiry()
        self.check_mac_claims(queue, saved)

    def check_mac_claims(self, queue: records.QueueRead, saved: limits_view.Background) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, quiet = root / "project", root / "quiet"
            env = fixture_git_environment(root)
            for folder in (source, quiet):
                _ = subprocess.run(["git", "init", "-q", str(folder)], env=env, check=True, capture_output=True,
                                   timeout=TEST_HANG_GUARD_SECS)
                _ = subprocess.run(["git", "-C", str(folder), "remote", "add", "origin",
                                    f"https://example.invalid/team/{folder.name}"], env=env, check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            settings = root / "mac.conf"
            _ = settings.write_text("linux_only.project=linux_package\nlinux_only.quiet=\n", encoding="utf-8")
            _ = write_config_fixture(root / "build_targets.conf",
                "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac.conf\n"
                + "lanes.mac.project=1\nlanes.mac.quiet=1\n" + UNREACHABLE_WAIT_FIXTURE)
            claims = root / "claims"
            claims.mkdir()
            since = datetime(2026, 11, 22, 12, tzinfo=UTC)
            block = claim_state.ActiveMacBlock("holder", "fixture", since, since + timedelta(hours=1),
                claim_state.HolderQueue("holder"), claim_state.NoShowrunner(), "not_configured",
                claim_state.FreeMessageNotNeeded())
            mac_test.write_block(root / "block.json", block)
            started = process_start.process_start(os.getpid())
            assert isinstance(started, process_start.Started)
            record: claim_state.RemoteJobClaim = {"claim_id": "project-claim", "episode": "episode", "attempt": "attempt",
                "submitting_session": "build", "pid": os.getpid(), "proc_start": started.start, "what": "test",
                "worktree": str(source), "since": since.isoformat(), "repo_name": "project",
                "repo_key": "https://example.invalid/team/project",
                "remote_host": "fixture-host"}
            for path in (claims / "one.json", claims / "copy.json"):
                mac_test.write_json(path, record)
            cleanup: claim_state.RemoteJobClaim = {**record, "claim_id": "cleanup", "submitting_session": "cleanup",
                "repo_name": "cleanup", "repo_key": "https://example.invalid/team/cleanup", "cleanup_pending": True}
            mac_test.write_json(claims / "cleanup.json", cleanup)
            whole: claim_state.RemoteJobClaim = {**record, "claim_id": "whole", "worktree": "relative"}
            del whole["repo_name"], whole["repo_key"]
            waits = limits_view.visible_waits(queue_view.QueueModel(queue, {}), {}, {})

            def show(snapshot: targets.TargetSnapshot) -> limits_view.BuildLimits:
                mac = limits_view.read_mac(snapshot)
                return limits_view.build_limits(queue, (snapshot,), waits, {},
                    {"build": "Build name", "cleanup": "Cleanup name"}, saved, UTC, mac=mac)

            with (mock.patch.dict(os.environ, {"CONF_DIR": str(root), "MAC_TEST_STATE_DIR": str(root)}),
                  mock.patch.object(mac_test, "holder_name", return_value="holder"),
                  mock.patch.object(targets, "utc_now", return_value=since)):
                target = target_config.configured_ssh_target("mac")
                normal = show(targets.ssh_target_snapshot(target))
                _ = (root / "block.json").write_text("{", encoding="utf-8")
                bad_block = show(targets.ssh_target_snapshot(target))
                _ = subprocess.run(["git", "-C", str(source), "remote", "set-url", "origin",
                                    "https://example.invalid/team/other"], env=env, check=True,
                                    capture_output=True, timeout=TEST_HANG_GUARD_SECS)
                for path in (claims / "one.json", claims / "copy.json"):
                    mac_test.write_json(path, {**record, "repo_key": ""})
                keyless = show(targets.ssh_target_snapshot(target))
                for path in (claims / "one.json", claims / "copy.json"):
                    mac_test.write_json(path, {**record, "repo_key": "https://example.invalid/team/other"})
                mac_test.write_json(claims / "unknown.json",
                                    {**record, "claim_id": "unknown", "repo_key": "https://example.invalid/"})
                unresolved = show(targets.ssh_target_snapshot(target))
                (claims / "unknown.json").unlink()
                mac_test.write_json(root / "run.json", whole)
                full_mac = show(targets.ssh_target_snapshot(target))
                _ = (claims / "corrupt.json").write_text("{", encoding="utf-8")
                bad_claims = show(targets.ssh_target_snapshot(target))
        self.assertEqual(normal.mac.state, "Held until 13:00 UTC")
        self.assertEqual(bad_block.mac.state, "Not available")
        for shown in (normal, bad_block):
            mac_cells = {row.name: row.mac for row in shown.repositories}
            self.assertEqual((mac_cells["project"].used, mac_cells["project"].limit, mac_cells["project"].runs),
                             (1, 1, ["Build name"]))
            self.assertNotIn("cleanup", mac_cells)
            self.assertEqual(shown.mac.unattributed, 1)
            self.assertEqual((mac_cells["quiet"].used, mac_cells["quiet"].limit), (0, 1))
        # A Mac claim with no repository key holds the whole Mac, so the heading counts it.
        self.assertEqual((keyless.mac.unattributed, keyless.mac.unattributed_note, keyless.mac.waits),
                         (2, "", normal.mac.waits))
        keyless_cells = {row.name: row.mac for row in keyless.repositories}
        self.assertIsNone(keyless_cells["project"].used)
        self.assertEqual(unresolved.mac.unattributed, 1)
        self.assertEqual(unresolved.mac.waits, normal.mac.waits)
        unresolved_cells = {row.name: row.mac for row in unresolved.repositories}
        self.assertEqual(unresolved_cells["project"].used, 2)
        self.assertNotIn("other", unresolved_cells)
        self.assertTrue(mac_test.run_holds_work(cleanup))
        self.assertEqual(full_mac.mac.unattributed, 2)
        self.assertEqual(full_mac.mac.unattributed_note, "")
        self.assertTrue(all(row.mac.limit is None and row.mac.used != 0 for row in full_mac.repositories))
        self.assertEqual(sum(row.mac.used or 0 for row in full_mac.repositories), 1)
        self.assertTrue(all(row.mac == limits_view.Cell(waits=row.mac.waits) for row in bad_claims.repositories))
        self.assertEqual(full_mac.mac.waits, bad_claims.mac.waits)

    def check_policy_evidence(self, queue: records.QueueRead, saved: limits_view.Background,
                              admitted: records.Reservation, primary: str, fork: str) -> None:
        root_key = "git-root:fixture"
        policy = records.RepositoryRunLimits({
            "natedev.project": 2, "natedev.project-local": 1, f"natedev.{root_key}": 1,
        }, "merge-owner")

        def show(*reservations: records.Reservation,
                 waits: tuple[limits_view.VisibleWait, ...] = ()) -> limits_view.BuildLimits:
            reading = replace(queue, explanation=replace(queue.explanation,
                policy=replace(queue.explanation.policy, repository_runs=policy),
                local_occupancy=records.LocalAdmissionOccupancy(reservations, {})))
            return limits_view.build_limits(reading, (), waits, {}, {}, saved, UTC)

        def project(shown: limits_view.BuildLimits) -> limits_view.Cell:
            return next(row.natedev for row in shown.repositories if row.name == "project")

        matching: records.Reservation = {**admitted, "repo_identity": primary}
        origin_only: records.Reservation = {**fixture_reservation(501, 0, step="check"), "repo_identity": primary}
        shown = show(matching, origin_only)
        self.assertEqual((project(shown).used, project(shown).limit, project(shown).other_used), (1, 2, 0))
        self.assertEqual(shown.natedev.unattributed, 1)

        unknown: records.Reservation = {**origin_only, "repo": "project", "repo_identity": fork}
        unmatched = show(matching, unknown)
        self.assertEqual(unmatched.natedev.unattributed, 1)
        self.assertEqual([row.name for row in unmatched.repositories], [row.name for row in shown.repositories])
        self.assertEqual(project(unmatched).other_used, 0)

        alias: records.Reservation = {**fixture_reservation(502, 0, step="gate"), "repo": "project-local",
                                      "repo_identity": primary}
        separate = show(matching, alias)
        self.assertEqual((project(separate).used, project(separate).limit), (1, 2))
        self.assertEqual(separate.natedev.unattributed, 1)
        meters = {metric.label: (metric.used, metric.limit) for metric in separate.natedev.shared}
        self.assertNotIn("project run limit", meters)
        self.assertNotIn("project-local run limit", meters)

        def limit_wait(position: int, key: str, name: str) -> limits_view.VisibleWait:
            step = replace(queue.view.waiting[0], folder="", project="",
                           reason=records.RunLimitWait(1, 1, key, "natedev"))
            return limits_view.VisibleWait(queue_view.WaitingBuild(position, step), name)

        private = show(matching, waits=(
            limit_wait(1, root_key, "First"), limit_wait(2, root_key + "-other", "Second"),
        ))
        self.assertEqual([group.names for group in private.natedev.waits.values()], [["First"], ["Second"]])

    def check_page(self, shown: limits_view.BuildLimits, *, quiet_aws_limit: str) -> None:
        current, previous = cast(list[str], test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            const limits = data.build_limits;
            renderBuildLimits(limits);
            const current = $('build-limits-content').innerHTML;
            delete limits.mac;
            delete limits.words.mac;
            limits.repositories.forEach(row => { delete row.mac; });
            renderBuildLimits(limits);
            return [current, $('build-limits-content').innerHTML];
        })()""",
            {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True))
        table = ElementTree.fromstring(f"<root>{current}</root>")
        old_table = ElementTree.fromstring(f"<root>{previous}</root>")
        headings = table.findall(".//thead/tr/th")
        self.assertEqual([heading.text for heading in old_table.findall(".//thead/tr/th")],
                         [headings[index].text for index in (0, 1, 3)])
        for row, old_row in zip(table.findall(".//tbody/tr"), old_table.findall(".//tbody/tr"), strict=True):
            self.assertEqual(row.findtext("th"), old_row.findtext("th"))
            self.assertEqual(["".join(cell.itertext()) for cell in old_row.findall("td")],
                             ["".join(row.findall("td")[index].itertext()) for index in (0, 2)])
        for selector, count in (
            ("th/div[@data-tip='limit:machine:natedev']", 2),
            ("td[@data-tip='limit:cell:mac:project']/span", 1),
            ("td[@data-tip='limit:cell:aws:hana']/span", 1),
        ):
            badge = table.find(f".//{selector}/span[@data-wait-count='{count}']")
            assert badge is not None
            self.assertEqual(badge.findtext("span"), str(count))
            self.assertIsNotNone(badge.find("{http://www.w3.org/2000/svg}svg[@class='lucide lucide-hourglass']"))
        self.assertNotIn("wait behind an earlier step", current)
        self.assertNotIn("Regular step", current)
        self.assertIsNone(table.find(".//tbody/tr/th/small"))
        project = next(row for row in table.findall(".//tbody/tr") if row.findtext("th") == "project")
        self.assertEqual(project.findtext(".//span[@class='build-limit-value']"), "1")
        self.assertIsNotNone(project.find(".//span[@data-lane-mark='run']"))
        self.assertIsNotNone(project.find(".//span[@data-lane-mark='merge']"))
        self.assertNotIn("regular", current)
        quiet = next(row for row in table.findall(".//tbody/tr") if row.findtext("th") == "quiet")
        cells = quiet.findall("td")
        self.assertEqual([cell.findtext(".//span[@class='build-limit-value']") for cell in cells],
                         ["∞", "—", quiet_aws_limit])
        self.assertEqual(len(quiet.findall(".//button[@disabled]")), 6)

    def check_cache_expiry(self) -> None:
        cache = limits_view.SourceCache[int]()
        today, tomorrow = date(2026, 1, 1), date(2026, 1, 2)

        def read() -> int:
            raise AssertionError("Run the refresh under fixture control")

        with mock.patch.object(Thread, "start"):
            self.assertIs(cache.current(0, 10, read, key=today), limits_view.ReadingState.OMITTED)
            result: Future[limits_view.SourceSample[int]] = Future()
            result.set_result(limits_view.SourceSample(5, 0, today))
            cache.pending = result
            self.assertEqual(cache.current(9, 10, read, key=today), 5)
            self.assertIs(cache.current(9, 10, read, key=tomorrow), limits_view.ReadingState.OMITTED)
            self.assertIs(cache.current(20, 10, read, key=today), limits_view.ReadingState.OMITTED)
            result = Future()
            result.set_result(limits_view.SourceSample(limits_view.ReadingState.UNAVAILABLE, 20, today))
            cache.pending = result
            self.assertIs(cache.current(21, 10, read, key=today), limits_view.ReadingState.UNAVAILABLE)

    def check_hana_claim(self, origin: str, queue: wire.CloudQueueRead) -> None:
        transport = HanaControlTransport(Path("private-hana.conf"), "fixture-host")
        policy = hana_placement.EnabledHanaRoute(origin, ("check",), 1, 100)
        identity = hana_box.DeploymentIdentity("deployment", "instance", "request", "region")
        boot = hana_box.VerifiedBoot("boot", "token")
        generation = hana_placement.generation_text(hana_placement.HanaHostGeneration("deployment", "token", "boot"))
        lifecycle = hana_box.HanaLifecycleEvidence(identity, hana_box.Lifecycle.STARTING, boot, hana_box.NoOperation(),
            hana_box.NoDeliveredPermit(), (hana_box.WorkClaim("claim", "token", 10),), 10)
        record: claim_state.RemoteJobClaim = {"claim_id": "claim", "episode": "episode", "attempt": "attempt",
            "remote_host": transport.host, "submitting_session": "", "pid": 5, "proc_start": "start",
            "what": "check", "since": "", "repo_name": "hana", "repo_key": origin, "worktree": "",
            "instance_generation": generation}
        claim = claim_state.HeldClaim(claim_state.RepositoryScope("hana", origin), Path("claim"), record)
        controller = mock.Mock(spec=hana_box.HanaController, read_saved_lifecycle=mock.Mock(return_value=lifecycle))
        with (mock.patch.object(hana_placement, "controller_for", return_value=controller),
              mock.patch.object(claim_state, "state_paths"),
              mock.patch.object(claim_state, "read_claims", side_effect=[(claim,), (claim,), (), ()])):
            self.assertEqual(limits_view.hana_use("fixture", transport, origin), 1)
            self.assertIs(limits_view.hana_use("fixture", transport, origin), limits_view.ReadingState.OMITTED)

        route = limits_view.HanaRoute("fixture", transport, origin, 1)
        hana_routes = (route,)
        routes = limits_view.AwsRoutes(hana_routes, frozenset({"fixture"}))
        refresh = limits_view.LimitsRefresh(10, 10)
        refresh.routes.sample = limits_view.SourceSample(routes, 19, None)
        occupancy: dict[limits_view.HanaRoute, int | limits_view.ReadingState] = {route: 1}
        refresh.hana_occupancy.sample = limits_view.SourceSample(occupancy, 0, hana_routes)
        refresh.hana_occupancy.pending = Future()
        with mock.patch.object(Thread, "start"):
            shown = refresh.current(head_reading(), 20, 20)
        self.assertEqual(shown.aws_targets, routes.targets)
        self.assertEqual(shown.hana, (limits_view.HanaCapacity(origin, 1, limits_view.ReadingState.OMITTED),))

        alias = replace(route, target="fixture-alias")
        both = limits_view.AwsRoutes((route, alias), frozenset({route.target, alias.target}))
        folder = "/fixture/hana-cloud"
        gate = replace(queue.cloud[0], wait=records.ReadyForAdmission(),
                       identity=replace(queue.cloud[0].identity, folder=folder))
        cloud_queue = replace(queue, cloud=(gate,))
        origins = limits_view.Origins(resolved={folder: origin})

        def cloud_limits(routes: limits_view.AwsRoutes | limits_view.ReadingState,
                         occupancy: Mapping[limits_view.HanaRoute, int | limits_view.ReadingState]
                         | limits_view.ReadingState, *,
                         current: wire.CloudQueueRead = cloud_queue) -> limits_view.BuildLimits:
            saved = limits_view.background(frozenset({origin, "https://example.invalid/team/other"}),
                                           shown.aws_money, target_config.CappedLane(1),
                                           routes, occupancy, origins)
            return limits_view.build_limits(current, (), (), {}, {}, saved, UTC)

        def hana_cell(limits: limits_view.BuildLimits) -> limits_view.Cell:
            return next(row.aws for row in limits.repositories if row.name == "hana")

        for missing in limits_view.ReadingState:
            with self.subTest(routes=missing):
                self.assertEqual(hana_cell(cloud_limits(missing, missing)), limits_view.Cell())
        cloud_only = hana_cell(cloud_limits(limits_view.AwsRoutes(), limits_view.ReadingState.OMITTED))
        self.assertEqual((cloud_only.policy, cloud_only.used, cloud_only.runs, cloud_only.other_used),
                         (limits_view.CellPolicy.NO_LIMIT, 1, ["hana"], 0))
        for alias_used in (0, 1):
            with self.subTest(alias_used=alias_used):
                cell = hana_cell(cloud_limits(both, {route: 0, alias: alias_used}))
                self.assertEqual((cell.used, cell.limit), (0, 1) if alias_used == 0 else (None, None))
                self.assertEqual(cell.other_used, 1)
        other = replace(alias, repository_key="https://example.invalid/team/other")
        across_rows = replace(both, hana=(route, other))
        across = cloud_limits(across_rows, {route: 0, other: 0})
        cells = {row.name: row.aws for row in across.repositories}
        for name in ("hana", "other"):
            self.assertEqual((cells[name].policy, cells[name].used, cells[name].limit),
                             (limits_view.CellPolicy.UNRESOLVED, None, None))

        with self.subTest(routes="one unreadable Hana route"):
            targets = tuple(target_config.SshTarget(name, "linux", transport.settings) for name in (route.target, alias.target))
            config = conf.ConfigRead("fixture", Path("fixture.conf"), {}, False)
            with (mock.patch.object(conf, "read", return_value=config),
                  mock.patch.object(target_config, "read_targets", return_value=targets),
                  mock.patch.object(target_config, "read_execution_transport", return_value=transport),
                  mock.patch.object(hana_placement, "read_settings", side_effect=[policy, ValueError("unreadable route")])):
                partial_routes = limits_view.aws_routes()
            partial = cloud_limits(partial_routes, {route: 1})
            self.assertEqual(hana_cell(partial), limits_view.Cell())
            self.assertEqual(partial.aws.shared[0].used, 1)

        with self.subTest(origin="unresolved AWS run"):
            unknown = replace(gate, owner=queue.cloud[1].owner, identity=replace(gate.identity, folder=""))
            current = replace(cloud_queue, cloud=(gate, unknown))
            for known_routes in (limits_view.AwsRoutes(), routes):
                hidden = cloud_limits(known_routes, {route: 1}, current=current)
                cell = hana_cell(hidden)
                cpu_confirmed = known_routes is routes
                self.assertEqual((cell.used, cell.runs, cell.other_used, cell.other),
                                 (1, [], 1, ["hana"]) if cpu_confirmed else (1, ["hana"], 0, []))
                self.assertEqual(hidden.aws.shared[0].used, 2)
                self.assertEqual(cell.limit, 1 if cpu_confirmed else None)
                rendered = test_memory_hover.MemoryHoverTests().page_expression(
                    "limitCell(data.cell, data.words, 'aws')",
                    {"cell": snapshot_codec.snapshot_value(cell), "words": limits_view.PAGE_WORDS}, limits=True)
                assert isinstance(rendered, str)
                self.assertIn('data-lane-mark="run"', rendered)
                self.assertIn("lucide-loader-circle", rendered)


class MachineFactsLineTests(unittest.TestCase):
    """The facts line under each machine heading, from the saved machine facts."""

    def saved(self, written: float = 1000.0) -> machine_facts.SavedFacts:
        return {"version": machine_facts.VERSION, "written": written, "machines": {
            "natedev": machine_facts.facts("read", load=52.71, cpus=32, battery={"percent": 100, "mains": True}),
            "mac": machine_facts.facts("read", link_ms=3.2, load=19.56, cpus=12, battery={"percent": 85, "mains": False}),
            "aws": machine_facts.facts("no_box")}}

    def line(self, saved: machine_facts.SavedFacts | machine_facts.FactsUnread, machine: machine_facts.Machine,
             now: float = 1000.0) -> str:
        return limits_view.machine_facts_display(saved, machine, now, UTC)[0]

    def test_each_machine_shows_its_line(self) -> None:
        saved = self.saved()
        self.assertEqual(self.line(saved, "natedev"), "load 52.7/32")
        self.assertEqual(self.line(saved, "mac"), "link 3 ms · load 19.6/12")
        self.assertEqual(self.line(saved, "aws"), "no box running")

    def test_a_charging_battery_on_mains_is_not_in_use(self) -> None:
        saved = self.saved()
        saved["machines"]["natedev"] = machine_facts.facts("read", load=52.71, cpus=32,
                                                           battery={"percent": 80, "mains": True})
        self.assertEqual(limits_view.machine_facts_display(saved, "natedev", 1000.0, UTC),
                         ("load 52.7/32", {"percent": 80, "mains": True}))

    def test_failures_show_their_words(self) -> None:
        saved = self.saved()
        saved["machines"].update({
            "natedev": machine_facts.facts("read", load=52.71, cpus=32),
            "mac": machine_facts.facts("unreachable", detail="timed out"),
            "aws": machine_facts.facts("failed", detail="ledger evidence is unavailable")})
        self.assertEqual(self.line(saved, "natedev"), "load 52.7/32")
        self.assertEqual(self.line(saved, "mac"), "link unreachable")
        self.assertEqual(self.line(saved, "aws"), "facts unreadable")
        saved["machines"]["mac"] = machine_facts.facts("load_unreadable", link_ms=0.4,
                                                       detail="Permission denied (publickey).")
        self.assertEqual(self.line(saved, "mac"), "link <1 ms · load unreadable")
        saved["machines"]["natedev"] = machine_facts.facts("read", load=52.71, cpus=32, battery="unreadable")
        self.assertEqual(self.line(saved, "natedev"), "load 52.7/32 · battery unreadable")

    def test_stale_and_missing_facts(self) -> None:
        saved = self.saved(written=datetime(2026, 11, 22, 14, 5, tzinfo=UTC).timestamp())
        fresh = saved["written"] + machine_facts.STALE_SECONDS
        self.assertEqual(self.line(saved, "mac", fresh), "link 3 ms · load 19.6/12")
        self.assertEqual(limits_view.machine_facts_display(saved, "mac", fresh + 1, UTC),
                         ("facts not sampled since 14:05", None))
        self.assertEqual(self.line(machine_facts.FactsUnread.VALUE, "natedev"), "facts not sampled")
        del saved["machines"]["aws"]
        self.assertEqual(self.line(saved, "aws", saved["written"]), "facts not sampled")

    def test_build_limits_carries_the_lines_to_the_page(self) -> None:
        reading = head_reading()
        saved = self.saved(written=reading.explanation.now)
        background = limits_view.Background(frozenset(), limits_view.Metric("money", None, None))
        shown = limits_view.build_limits(reading, (), (), {}, {}, background, UTC, facts=saved)
        self.assertEqual((shown.natedev.facts, shown.mac.facts, shown.aws.facts),
                         ("load 52.7/32",
                          "link 3 ms · load 19.6/12", "no box running"))
        missing = limits_view.build_limits(reading, (), (), {}, {}, background, UTC)
        self.assertEqual(missing.aws.facts, "facts not sampled")
        rendered = test_memory_hover.MemoryHoverTests().page_expression("""(() => {
            renderBuildLimits(data.build_limits);
            return $('build-limits-content').innerHTML;
        })()""", {"build_limits": snapshot_codec.snapshot_value(shown)}, limits=True)
        assert isinstance(rendered, str)
        self.assertIn('aria-label="battery 85% · in use"', rendered)
        self.assertIn('class="build-limit-battery num on-mains"', rendered)
        self.assertIn('aria-hidden="true">100%</span>', rendered)
        self.assertIn('<div class="build-limit-facts">no box running</div>', rendered)
