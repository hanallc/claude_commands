"""Check which differences between two validation reports are correct."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast

from scripts.list_copy.validation_result import (
    Comparison, OperationResult, PartResult, compare, compare_reports, read_report, write_joined_report, write_report,
)

PICTURE, NEW_PICTURE, OTHER_PICTURE = "0a1b2c3d4e5f", "f5e4d3c2b1a0", "111122223333"
REQUEST, NEW_REQUEST = "ab" * 48, "cd" * 48
DAY = "2030-01-04"
# The IDs of two real producers.
NORTH, SOUTH = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
READY = "work.ready Validate the work.ready item — Late: no ETA"
HELD = "work.held Validate the work.held item — Late: no ETA"
NUMBERED = "L80 Validate the work.held item — Late: no ETA"
COPIED = ("L12 The first copied item — Late: no ETA", "L34 The second copied item — Late: the ETA passed")


def sent(text: str, *arguments: str) -> dict[str, object]:
    return {"time": "wake", "program": "send", "arguments": ["--to", *arguments], "text": text}


def notice(recipient: str, *lines: str, day: str = DAY, count: int | None = None) -> dict[str, object]:
    heading = f"Late Working items for {day} ({len(lines) if count is None else count})"
    return sent("\n".join((heading, *lines)), recipient, "--key", f"list-late:{day}:{recipient}", "--once-per-key")


def found_work(*numbers: int) -> dict[str, object]:
    return {"code": {"agent_questions": json.dumps([{"id": "W1", "number": number} for number in numbers])}}


def rank(number: int, item: str = "plan") -> dict[str, object]:
    return {"texts": {"later": f"Rank 1. After #{number} Validate the {item} item"}}


def wake(outbox: Sequence[object], *recipients: str) -> list[OperationResult]:
    """Give one turn of the scheduled job, with a late record for each of these recipients."""
    return [OperationResult("wake", {f"keeper/list/.late-working/{name}": {"text": DAY + "\n"} for name in recipients},
                            outbox, {}, {})]


def write_parts(folder: Path, *parts: tuple[str, Sequence[OperationResult]]) -> None:
    """Save the joined report of these parts."""
    results: list[PartResult] = []
    for name, operations in parts:
        write_report(folder / name, folder.name, operations, expected=len(operations))
        results.append(PartResult(name, 0, len(operations), 1.0, read_report(folder / name)))
    write_joined_report(folder, folder.name, results)


class CompareRulesTest(unittest.TestCase):
    def assert_compare(self, approved: Sequence[OperationResult], new: Sequence[OperationResult], expected: str) -> None:
        with (tempfile.TemporaryDirectory() as name, redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO())):
            for folder, results in (("approved", approved), ("new", new)):
                write_report(Path(name, folder), folder, results, expected=len(results))
            status = compare(Path(name, "approved"), Path(name, "new"))
        self.assertEqual((output.getvalue(), status), (expected, int(bool(expected))))

    def assert_records(self, approved: Sequence[object], new: Sequence[object], expected: str = "") -> None:
        """Compare one operation for each value. The operations have the names 1, 2 and so on."""
        def results(values: Sequence[object]) -> list[OperationResult]:
            return [OperationResult(str(index), value, [], {}, {}) for index, value in enumerate(values, 1)]

        self.assert_compare(results(approved), results(new), expected)

    def assert_outbox(self, approved: Sequence[object], new: Sequence[object], *, same: bool) -> None:
        self.assert_compare([OperationResult("wake", {}, approved, {}, {})], [OperationResult("wake", {}, new, {}, {})],
                            "" if same else "wake: outbox\n")

    def test_a_picture_keeps_its_references(self) -> None:
        def words(first: str, second: str, link: str) -> list[object]:
            return [{"next_step": f"act on nate's answer to picture {first}"}, {"note": f"Image {second}: good"},
                    {"text": f"http://127.0.0.1:8765/images/{link}/image.png"}]

        approved = words(PICTURE, PICTURE, PICTURE)
        self.assert_records(approved, words(NEW_PICTURE, NEW_PICTURE, NEW_PICTURE))
        self.assert_records(approved, words(NEW_PICTURE, NEW_PICTURE, OTHER_PICTURE), "3: records\n")
        self.assert_records(words(PICTURE, PICTURE, OTHER_PICTURE), words(NEW_PICTURE, NEW_PICTURE, NEW_PICTURE),
                            "3: records\n")
        self.assert_records(approved, words("missing", NEW_PICTURE, NEW_PICTURE), "1: records\n")

    def test_random_characters_without_the_words_of_a_picture_are_a_difference(self) -> None:
        self.assert_records([{"note": f"Color {PICTURE}"}], [{"note": f"Color {NEW_PICTURE}"}], "1: records\n")

    def test_a_question_back_keeps_its_request(self) -> None:
        def request(question: str, identity: str) -> dict[str, object]:
            return {"conversation": json.dumps({"request": f"question-back/{question}/{identity}!id:ask"})}

        approved = [request("W1", REQUEST), request("W1", REQUEST)]
        self.assert_records(approved, [request("W1", NEW_REQUEST), request("W1", NEW_REQUEST)])
        self.assert_records(approved, [request("W1", NEW_REQUEST), request("W1", REQUEST)], "2: records\n")
        self.assert_records(approved, [request("W2", NEW_REQUEST), request("W1", NEW_REQUEST)], "1: records\n")

    def test_new_items_have_one_distance_between_the_runs(self) -> None:
        approved = [found_work(80), found_work(80, 81), rank(87)]
        self.assert_records(approved, [found_work(62), found_work(62, 63), rank(69)])
        self.assert_records(approved, [found_work(62), found_work(62, 62), rank(69)], "2: records\n")
        self.assert_records(approved, [found_work(62), found_work(62, 63), rank(70)], "3: records\n")
        self.assert_records(approved, [found_work(62), found_work(62, 63), rank(69, "other")], "3: records\n")

    def test_each_part_has_its_own_distance(self) -> None:
        def add(name: str, number: int) -> OperationResult:
            return OperationResult(name, found_work(number), [], {}, {})

        no_producer = "Late notices: no such producer."
        with tempfile.TemporaryDirectory() as name:
            approved, new = Path(name, "approved"), Path(name, "new")
            no_number = OperationResult("read", {}, [], {}, {})
            write_parts(approved, ("base", [add("add", 80)]), ("work", [add("queue", 80)]), ("plans", [no_number]))
            write_parts(new, ("base", [add("add", 62)]), ("work", [add("queue", 67)]), ("plans", [no_number]))
            self.assertEqual(compare_reports(approved, new), Comparison([], [
                no_producer, "Item numbers of part base: distance -18.", "Item numbers of part work: distance -13.",
                "Item numbers of part plans: no number compared."]))
            write_parts(approved, ("base", [add("add", 80), add("queue", 80)]))
            write_parts(new, ("base", [add("add", 62), add("queue", 67)]))
            self.assertEqual(compare_reports(approved, new), Comparison(
                ["queue: records"], [no_producer, "Item numbers of part base: distance -18, -13."]))

    def test_a_note_names_each_real_producer_with_a_late_notice_in_one_report(self) -> None:
        north, south, producer = notice(NORTH, *COPIED), notice(SOUTH, COPIED[0]), notice("producer", READY)
        with tempfile.TemporaryDirectory() as name:
            approved, new = Path(name, "approved"), Path(name, "new")
            # The second turn loses the same producer. One line is sufficient for the part.
            write_parts(approved, ("work", wake([north, producer], NORTH, "producer") * 2))
            write_parts(new, ("work", wake([producer, south], "producer", SOUTH) * 2))
            notes = [f"Late notice only in approved: {NORTH}, part work.", f"Late notice only in new: {SOUTH}, part work."]
            numbers = "Item numbers of part work: no number compared."
            self.assertEqual(compare_reports(approved, new), Comparison([], [*notes, numbers]))
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(compare(approved, new), 0)
            self.assertEqual((output.getvalue(), errors.getvalue().splitlines()), ("", [*notes, numbers]))
            self.assertEqual(compare_reports(approved, approved).notes, ["Late notices: no such producer.", numbers])

    def test_other_numbers_are_a_difference(self) -> None:
        for name, old, new in (
            ("exceptions", '[{"number": 2}]', '[{"number": 3}]'),
            ("next_step", "After #80 Read the real item", "After #81 Read the real item"),
            ("reasons", "1 day late", "2 days late"),
        ):
            with self.subTest(name=name):
                self.assert_records([{name: old}], [{name: new}], "1: records\n")

    def test_the_page_server_can_write_a_projection_in_any_operation(self) -> None:
        projection = {"keeper/.list-projection/work.ready.json.z": {"changed": True}}
        self.assert_records([{**projection, "work.ready": {"state": "Queued"}}], [{"work.ready": {"state": "Queued"}}])
        self.assert_records([{**projection, "work.ready": {"state": "Queued"}}], [projection], "1: records\n")

    def test_late_notices_on_the_next_day_have_other_copied_items(self) -> None:
        first = sent("The item is ready.", "east")
        approved = [first, notice("north", COPIED[0], COPIED[1]), notice("producer", READY, HELD, COPIED[0])]
        # On the next day an item is closed, another item is late, and the disk gives another order.
        self.assert_outbox(approved, [first, notice("producer", HELD, READY), notice("north", COPIED[1])], same=True)
        self.assert_outbox(approved, [notice("north", COPIED[1]), first, notice("producer", HELD, READY)], same=False)

    def test_a_late_notice_keeps_each_line_of_a_test_item(self) -> None:
        approved = [notice("north", *COPIED), notice("producer", READY, HELD, COPIED[0])]
        for name, new in (
            ("missing test item", notice("producer", READY, COPIED[0])),
            ("test item two times", notice("producer", READY, HELD, HELD, COPIED[0])),
            ("wrong reason", notice("producer", READY, HELD.replace("no ETA", "the ETA passed"), COPIED[0])),
            ("test item in the wrong notice", notice("producer", READY, COPIED[0])),
            ("wrong count", notice("producer", READY, HELD, COPIED[0], count=2)),
            ("wrong day", notice("producer", READY, HELD, COPIED[0], day="2030-01-05")),
            ("test item with its number", notice("producer", READY, HELD, COPIED[0], NUMBERED)),
            ("copied item with no reason", notice("producer", READY, HELD, "L12 The first copied item")),
        ):
            north = notice("north", *COPIED, *((HELD,) if name == "test item in the wrong notice" else ()))
            with self.subTest(name=name):
                self.assert_outbox(approved, [north, new], same=False)

    def test_another_producer_can_have_late_copied_items_on_the_next_day(self) -> None:
        north, south, producer = notice(NORTH, *COPIED), notice(SOUTH, COPIED[0]), notice("producer", READY)
        approved = wake([north, producer], NORTH, "producer")
        self.assert_compare(approved, wake([producer, south], "producer", SOUTH), "")
        self.assert_compare(approved, wake([producer], "producer"), "")
        self.assert_compare(approved, wake([north], NORTH), "wake: records\nwake: outbox\n")

    def test_a_notice_to_a_role_of_the_run_stays(self) -> None:
        # The keeper and the test roles have a name in the report, not an ID.
        producer = notice("producer", READY)
        for role in ("keeper", "work-east"):
            with self.subTest(role=role):
                approved = wake([notice(role, *COPIED), producer], role, "producer")
                self.assert_compare(approved, wake([producer, notice(role, COPIED[1])], role, "producer"), "")
                self.assert_compare(approved, wake([producer], "producer"), "wake: records\nwake: outbox\n")
                self.assert_compare(wake([producer], "producer"), approved, "wake: records\nwake: outbox\n")

    def test_a_real_producer_gets_no_test_item(self) -> None:
        producer = notice("producer", READY)
        wrong = notice(NORTH, COPIED[0], NUMBERED)
        self.assert_compare(wake([producer], "producer"), wake([producer, wrong], "producer", NORTH),
                            "wake: records\nwake: outbox\n")

    def test_a_copied_notice_and_its_record_must_agree(self) -> None:
        north, producer = notice(NORTH, *COPIED), notice("producer", READY)
        approved = wake([north, producer], NORTH, "producer")
        wrong_target = {**north, "arguments": ["--to", SOUTH, *cast(list[str], north["arguments"])[1:]]}
        for name, new, expected in (
            ("no notice", wake([producer], NORTH, "producer"), "wake: records\n"),
            ("no record", wake([north, producer], "producer"), "wake: outbox\n"),
            ("two notices", wake([north, north, producer], NORTH, "producer"), "wake: outbox\n"),
            ("other recipient", wake([north, producer], SOUTH, "producer"), "wake: records\nwake: outbox\n"),
            ("other target", wake([wrong_target, producer], NORTH, "producer"), "wake: records\nwake: outbox\n"),
            ("other day", wake([notice(NORTH, *COPIED, day="2030-01-05"), producer], NORTH, "producer"),
             "wake: records\nwake: outbox\n"),
            ("wrong count", wake([notice(NORTH, *COPIED, count=3), producer], NORTH, "producer"),
             "wake: records\nwake: outbox\n"),
        ):
            with self.subTest(name=name):
                self.assert_compare(approved, new, expected)


if __name__ == "__main__":
    _ = unittest.main()
