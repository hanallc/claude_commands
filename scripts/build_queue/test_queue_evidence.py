"""The Builds page shows the memory amounts from the saved admission pass."""

import unittest

from scripts.build_queue import admission_records as records, queue_evidence
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import admission_policy_fixture
from scripts.message.unit_labels import UnitLabels

GIB = records.GIB


class StepLabelsTests(unittest.TestCase):
    def test_an_unknown_staff_name_keeps_the_recorded_caller(self) -> None:
        step = records.WaitingStep(123, "fixture", "saved caller", "nextest", "/private/widget",
                                   0, GIB, records.ReadyForAdmission(), unit="unit")
        labels = {"fixture": UnitLabels("unregistered session", "showrunner", "unit")}
        label = queue_evidence.step_labels(step, labels)
        self.assertEqual((label.session, label.showrunner, label.unit), ("saved caller", "showrunner", "unit"))


class RoomTextTests(unittest.TestCase):
    def test_ci_amount_shows_mib_only_under_a_tenth_of_a_gib(self) -> None:
        for value, text in ((47 * GIB // 1024, "47 MiB"), (GIB // 10 - 1, "102 MiB"),
                            (GIB // 10, "0.1 GiB"), (22 * GIB, "22.0 GiB")):
            with self.subTest(value=value):
                self.assertEqual(queue_evidence.ci_amount(value), text)

    def test_room_text_shows_idle_ci_use_in_mib(self) -> None:
        room = gate.memory_room(records.HostMemory(20 * GIB, 64 * GIB),
            (records.RunMemory("run", 8 * GIB, records.AnonymousRunUse(3 * GIB)),),
            admission_policy_fixture(), ci_use=63 * GIB // 1024)
        assert isinstance(room, records.MemoryRoom)
        self.assertIn("anonymous use 3.0 GiB + CI use 63 MiB + free 20.0 GiB", queue_evidence.room_text(room))


    def test_cap_text_names_ci_use_and_its_printed_terms_sum_to_the_cap(self) -> None:
        for ci_use, swap_free, returned, text in (
            (0, 32 * GIB, 0, "Cap 20.0 GiB; anonymous use 3.0 GiB + free 20.0 GiB − safety 3.0 GiB; kept aside 5.0 GiB; room 12.0 GiB"),
            (4 * GIB, 32 * GIB, 0, "Cap 24.0 GiB; anonymous use 3.0 GiB + CI use 4.0 GiB + free 20.0 GiB − safety 3.0 GiB; kept aside 5.0 GiB; room 12.0 GiB"),
            (0, 22 * GIB, 0, "Cap 20.0 GiB; anonymous use 3.0 GiB + free 20.0 GiB − safety 3.0 GiB; kept aside 5.0 GiB; room 12.0 GiB"),
            (0, 22 * GIB, 3 * GIB, "Cap 17.0 GiB; anonymous use 3.0 GiB + free 20.0 GiB − safety 3.0 GiB − 3.0 GiB swap coming back; kept aside 5.0 GiB; room 9.0 GiB"),
        ):
            with self.subTest(ci_use=ci_use, swap_free=swap_free):
                room = gate.memory_room(records.HostMemory(20 * GIB, 64 * GIB, 32 * GIB, swap_free,
                                                          swap_in_window_bytes=returned),
                    (records.RunMemory("run", 8 * GIB, records.AnonymousRunUse(3 * GIB)),),
                    admission_policy_fixture(), ci_use=ci_use)
                assert isinstance(room, records.MemoryRoom)
                self.assertEqual(queue_evidence.room_text(room), text)

    def test_cap_text_shows_small_build_tool_use_in_mib(self) -> None:
        tools = 44 * GIB // 1024
        room = gate.memory_room(records.HostMemory(20 * GIB, 64 * GIB),
            (records.RunMemory("run", 8 * GIB, records.AnonymousRunUse(3 * GIB + tools)),),
            admission_policy_fixture())
        assert isinstance(room, records.MemoryRoom)
        self.assertEqual(queue_evidence.room_text(room, tool_use=tools),
            "Cap 20.1 GiB; anonymous use 3.0 GiB + other build tools 44 MiB + free 20.0 GiB"
            + " − safety 3.0 GiB; kept aside 5.0 GiB; room 12.0 GiB")

    def test_cap_text_names_other_build_tools_during_a_shortfall(self) -> None:
        room = gate.memory_room(
            records.HostMemory(2 * GIB, 64 * GIB, 32 * GIB, 22 * GIB, swap_in_window_bytes=GIB),
            (records.RunMemory("run", 8 * GIB, records.AnonymousRunUse(3 * GIB)),),
            admission_policy_fixture(), ci_use=GIB)
        assert isinstance(room, records.MemoryRoom)
        self.assertEqual(queue_evidence.room_text(room, tool_use=4 * GIB),
            "Cap 8.0 GiB; anonymous use 3.0 GiB + CI use 1.0 GiB + other build tools 4.0 GiB + free 2.0 GiB"
            + " − safety 2.0 GiB − 0.0 GiB swap coming back; kept aside 5.0 GiB; room 0.0 GiB; shortfall 7.0 GiB")

    def test_room_text_keeps_the_cap_unavailable_reason(self) -> None:
        reading = records.ReadingUnavailable("meminfo is missing")
        self.assertEqual(queue_evidence.room_text(reading), "Cap unavailable: meminfo is missing")
        room = gate.memory_room(records.HostMemory(20 * GIB, 64 * GIB),
            (records.RunMemory("run", 8 * GIB, records.RunUseUnavailable("memory.stat is missing")),),
            admission_policy_fixture())
        self.assertEqual(queue_evidence.room_text(room),
            "Cap unavailable: swap-backed use unavailable for run: memory.stat is missing; "
            + "free 20.0 GiB − safety 3.0 GiB; kept aside 8.0 GiB; room 9.0 GiB")
