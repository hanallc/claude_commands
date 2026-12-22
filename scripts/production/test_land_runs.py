"""Tests for the records of checkpoint lands that run now."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import patch

from scripts.build_queue import admission_records
from scripts.build_targets import target_config
from scripts.build_targets.exempt_test_support import EXEMPT_ID, EXEMPT_NAME, EXEMPT_ROW, exempt_staff
from scripts.lib.process_start import Started, process_start
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import checkpoint_gate, land_queue, land_runs, merge_checkpoint, merge_group_record, gate, staff
from scripts.production import test_merge_checkpoint_batch as group_tests
from scripts.production.merge_checkpoint_test_support import configure_test_environment, invoke_checkpoint


def setUpModule() -> None:
    configure_test_environment()


class LandRunTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"GATE_STATE_DIR": str(self.root)}))

    def test_state_folder_is_the_selected_one_or_the_default(self) -> None:
        for label, explicit in (("explicit state", True), ("default state", False)):
            with self.subTest(state=label), patch.dict(os.environ, {"HOME": str(self.root / label)}):
                _ = os.environ.pop("GATE_STATE_DIR", None)
                if explicit:
                    os.environ["GATE_STATE_DIR"] = str(self.root / "selected")
                    self.assertEqual(land_runs.state_dir(), self.root / "selected")
                else:
                    self.assertEqual(land_runs.state_dir(), Path.home() / ".local/state/gate")

    def test_a_land_is_running_only_while_its_process_holds_the_record(self) -> None:
        self.assertEqual(gate.gate_state_dir(), self.root)
        self.assertEqual(land_runs.running_lands(), {})
        with land_runs.landing(["a" * 40, "b" * 9], ["shelled images-card"]):
            self.assertEqual(land_runs.running_lands(), {"a" * 40: "shelled images-card", "b" * 9: ""})
        self.assertEqual(list(land_runs.lands_dir().iterdir()), [])
        self.assertEqual(land_runs.running_lands(), {})

    def test_land_keeps_the_group_id_in_the_running_record_and_result(self) -> None:
        group_id = "g-20261209T120000-aaaaaaaa"
        first, second = "a" * 40, "b" * 40
        path = land_runs.lands_dir() / f"{os.getpid()}.json"
        with land_runs.landing([first, second], ["alpha 1", "beta 2"], group_id=group_id):
            initial = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            self.assertEqual(initial.get("group_id"), group_id)
            land_runs.update_landing([second], ["beta 2"])
            updated = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            self.assertEqual(updated.get("group_id"), group_id)
            self.assertEqual(land_runs.running_lands(), {second: "beta 2"})
            land_runs.record_result(commit=second, production="sdlc", unit="beta", phase="2", landed=True,
                                    group_id=group_id)

        self.assertFalse(path.exists())
        land_runs.record_result(commit=first, production="sdlc", unit="alpha", phase="1", landed=True)
        results = land_runs.last_results()
        self.assertEqual(results[second].get("group_id"), group_id)
        self.assertFalse(results[first].get("group_id"))

    def test_merge_checkpoint_holds_the_record_while_a_batch_lands(self) -> None:
        seen: list[dict[str, str]] = []

        def land(_requests: object) -> int:
            seen.append(land_runs.running_lands())
            return 0

        requests = (SimpleNamespace(commit="a" * 40, production=SimpleNamespace(checkout=self.root, name="sdlc"),
                                    unit=SimpleNamespace(name="shelled"), phase="7"),
                    SimpleNamespace(commit="b" * 40, production=SimpleNamespace(checkout=self.root, name="sdlc"),
                                    unit=SimpleNamespace(name="phases"), phase="30"))
        with (patch.object(sys, "argv", ["merge_checkpoint.py", "--production", "sdlc", "--batch", str(self.root / "batch.txt")]),
              patch.object(merge_checkpoint, "batch_requests", return_value=requests),
              patch.object(merge_checkpoint, "merge_lock", return_value=contextlib.nullcontext()),
              patch.object(merge_checkpoint, "run_batch", side_effect=land)):
            self.assertEqual(merge_checkpoint.main(), 0)
        self.assertEqual(seen, [{"a" * 40: "shelled 7", "b" * 40: "phases 30"}])
        self.assertEqual(land_runs.running_lands(), {})

    def test_an_ended_or_unreadable_record_is_not_running(self) -> None:
        start = process_start(os.getpid())
        assert isinstance(start, Started)
        folder = land_runs.lands_dir()
        folder.mkdir(parents=True)
        _ = (folder / "ended.json").write_text(json.dumps({"pid": os.getpid(), "start": start.start + "0", "commits": ["e" * 40]}))
        _ = (folder / "broken.json").write_text("not json")
        _ = (folder / "partial.json").write_text(json.dumps({"pid": os.getpid()}))
        _ = (folder / "live.json").write_text(json.dumps({"pid": os.getpid(), "start": start.start, "commits": ["f" * 40]}))
        self.assertEqual(land_runs.running_lands(), {"f" * 40: ""})
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["broken.json", "live.json", "partial.json"])

    def test_a_short_hash_holds_its_full_commit(self) -> None:
        full = "0123456789" * 4
        self.assertTrue(land_runs.holds(frozenset({full[:9]}), full))
        self.assertTrue(land_runs.holds(frozenset({full}), full[:9]))
        self.assertFalse(land_runs.holds(frozenset({"9" * 9}), full))
        self.assertFalse(land_runs.holds(frozenset({""}), full))
        self.assertFalse(land_runs.holds(frozenset({full}), ""))


    def test_merge_checkpoint_records_each_land_result(self) -> None:
        request = cast(merge_checkpoint.MergeRequest, cast(object, SimpleNamespace(
            commit="a" * 40, phase="board", unit=SimpleNamespace(name="unit-board"), staff_record=None,
            production=SimpleNamespace(name="sdlc", checkout=self.root, merge_branch="main"))))
        stop = checkpoint_gate.Stop("conflicts", "held", "scripts/x.py conflicts\nmore", "resolve it")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(merge_checkpoint.report_checkpoint_stop(request, stop), 1)
        failed = land_runs.result_for(land_runs.last_results(), "a" * 9)
        assert failed is not None
        self.assertEqual((failed["landed"], failed["step"], failed["state"], failed["detail"], failed["unit"]),
                         (False, "conflicts", "held", "scripts/x.py conflicts\nmore", "unit-board"))
        with (patch.object(merge_checkpoint, "record"), patch.object(merge_checkpoint, "end_phase_scratch"),
              patch.object(merge_checkpoint, "production_checkpoint_step_record",
                           return_value=self.root / "steps" / "promotion"),
              contextlib.redirect_stdout(io.StringIO())):
            merge_checkpoint.finish_checkpoint(request, "b" * 40, "merge tests")
        landed = land_runs.result_for(land_runs.last_results(), "a" * 40)
        assert landed is not None
        self.assertTrue(landed["landed"])
        self.assertEqual(len(land_runs.results_path().read_text().splitlines()), 2)

    def test_the_results_keep_only_the_newest_rows_and_skip_bad_rows(self) -> None:
        with patch.object(land_runs, "KEPT_RESULTS", 3):
            for number in range(5):
                land_runs.record_result(commit=f"{number}" * 40, production="sdlc", unit="u", phase="p", landed=True)
        with land_runs.results_path().open("a") as stream:
            _ = stream.write("not json\n" + json.dumps({"commit": 7}) + "\n" + json.dumps({"unit": "u"}) + "\n")
        self.assertEqual(sorted(land_runs.last_results()), ["2" * 40, "3" * 40, "4" * 40])
        self.assertIsNone(land_runs.result_for(land_runs.last_results(), "0" * 40))
        self.assertIsNone(land_runs.result_for(land_runs.last_results(), ""))

    def test_a_result_without_a_time_does_not_replace_the_last_result(self) -> None:
        commit = "a" * 40
        land_runs.record_result(commit=commit, production="sdlc", unit="alpha", phase="1", landed=True)
        with land_runs.results_path().open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps({"commit": commit, "landed": False}) + "\n")

        result = land_runs.result_for(land_runs.last_results(), commit)
        assert result is not None
        self.assertTrue(result["landed"])

    def test_a_standalone_result_does_not_inherit_a_matching_group(self) -> None:
        commit, base = "a" * 40, "b" * 40
        row = land_queue.BatchCommit("alpha", "1", commit)
        member = merge_group_record.Member(row, f"alpha 1 {commit}", "L2467", "Change", "producer", commit)
        group = merge_group_record.create((member,), merge_group_record.Pinned("main", "sdlc", "all", base, base))
        _ = group.begin(merge_group_record.Step.GATING)

        with land_runs.landing([commit], ["alpha 1"]):
            land_runs.record_result(commit=commit, production="sdlc", unit="alpha", phase="1", landed=True)
        self.assertNotIn("group_id", land_runs.last_results()[commit])


class MergeUnitTests(unittest.TestCase):
    def test_the_exempt_unit_resolves_a_staff_id_or_a_unique_name(self) -> None:
        for value in (EXEMPT_ID, EXEMPT_NAME, ""):
            with self.subTest(value=value), exempt_staff(), patch.object(target_config, "lane_exempt_staff", return_value=value):
                self.assertEqual(land_runs.merge_staff_id(), EXEMPT_ID if value else None)

    def test_a_machine_with_no_staff_file_has_no_exempt_unit(self) -> None:
        with (patch.object(staff, "local_snapshot", side_effect=staff.StaffAbsent("no staff record")),
              patch.object(target_config, "lane_exempt_staff", return_value=EXEMPT_NAME)):
            self.assertIsNone(land_runs.merge_staff_id())

    def test_an_exempt_unit_with_no_row_or_an_unreadable_staff_file_is_refused_with_the_key_and_the_command(self) -> None:
        twin = replace(EXEMPT_ROW, id=staff.StaffId("00000000-0000-4000-8000-0000000000e2"))
        cases = {"no row": (exempt_staff(), "no staff row has this ID or name"),
                 "ambiguous": (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((EXEMPT_ROW, twin))),
                               "more than one staff row has this name"),
                 "unreadable": (patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("bad record")),
                                "cannot read the staff file")}
        for label, (members, reason) in cases.items():
            value = EXEMPT_NAME if label == "ambiguous" else "fixture-absent"
            with self.subTest(label), members, patch.object(target_config, "lane_exempt_staff", return_value=value):
                with self.assertRaises(target_config.ConfigError) as raised:
                    _ = land_runs.merge_staff_id()
                self.assertIn(f"build_targets.conf: lanes.exempt_unit={value!r}", str(raised.exception))
                self.assertIn(reason, str(raised.exception))
                self.assertIn(land_runs.STAFF_ROWS_COMMAND, str(raised.exception))

    def test_an_exempt_unit_with_no_row_gives_the_admission_configuration_no_exempt_unit_and_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as folder, exempt_staff():
            registry = Path(folder) / "build_targets.conf"
            _ = write_config_fixture(registry, "lanes.exempt_unit=fixture-absent\n")
            _ = write_config_fixture(Path(folder) / "build_admission.conf", "")
            with patch.dict(os.environ, {"CONF_DIR": folder}):
                config = admission_records.read_memory_config(report=False)
        self.assertEqual(config.policy.repository_runs.exempt_unit, "")
        self.assertEqual([entry.diagnostic for entry in config.diagnostics],
                         [f"warning: {registry}: lanes.exempt_unit='fixture-absent': no staff row has this ID or name."
                          + f" Run `{land_runs.STAFF_ROWS_COMMAND}` to show the rows."])


class GroupLandWriterTests(group_tests.GroupBatchFixture):
    def test_direct_batch_records_the_saved_group_and_resolved_commit(self) -> None:
        alpha = self.row("alpha", 1)
        self.queue_rows(alpha)
        running: list[land_runs.LandRecord] = []

        def gate_result(_: group_tests.GroupGateCall) -> tuple[int, str]:
            running.extend(land_runs.running_land_records())
            return self.red()

        with self.gate(gate_result):
            result = self.batch(alpha._replace(commit="origin/alpha-branch"), approve=False)
        self.assertEqual(result.returncode, 0, self.last_batch_output)
        record, = running
        group = self.group()
        self.assertEqual(record["commits"], [alpha.commit])
        self.assertEqual(record.get("group_id"), group.group_id)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[alpha.commit].get("group_id"), group.group_id)

    def test_run_group_records_the_claim_in_the_running_land_and_result(self) -> None:
        alpha = self.row("alpha", 1)
        self.queue_rows(alpha)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            claim = land_queue.claim_group()
        assert claim is not None
        running: list[land_runs.LandRecord] = []

        def gate_result(_: group_tests.GroupGateCall) -> tuple[int, str]:
            running.extend(land_runs.running_land_records())
            return self.red()

        def run_group() -> int:
            return land_queue.main(["run-group", claim.group_id])

        with self.gate(gate_result), patch.object(merge_checkpoint, "main", run_group):
            result = invoke_checkpoint([], self.env, self.checkout, self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record, = running
        self.assertEqual(record["commits"], [alpha.commit])
        self.assertEqual(record.get("group_id"), claim.group_id)
        with patch.dict(os.environ, {"GATE_STATE_DIR": self.env["GATE_STATE_DIR"]}):
            self.assertEqual(land_runs.last_results()[alpha.commit].get("group_id"), claim.group_id)


if __name__ == "__main__":
    _ = unittest.main()
