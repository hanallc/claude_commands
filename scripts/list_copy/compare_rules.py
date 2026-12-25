"""Tell if two validation reports hold the same results. Two correct runs can differ only in the values that this module names."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import cast

# image_store.py gives each picture 12 random characters. Only these words name a picture.
_PICTURE = r"(?:(?<=\bpicture )|(?<=\bImage )|(?<=/images/))(?P<picture>[0-9a-f]{12})(?![0-9a-f])"
# The page joins a random word and the mark of the shown update. Names does not name this length.
_QUESTION_BACK = r"(?<=question-back/)(?P<question>W\d+/)(?P<request>[0-9a-f]{96})(?![0-9a-f])"
# plan_results.py writes the number and the title of one item. The title names the test item.
_TITLED_ITEM = r"#(?P<titled>\d+)(?= Validate the )"
_RUN_VALUE = re.compile("|".join((_PICTURE, _QUESTION_BACK, _TITLED_ITEM)))
# The answer to found work holds the number of its new item. In other fields, "number" can be the number of a scheduled run.
_FOUND_WORK_VALUE = re.compile(_RUN_VALUE.pattern + r'|(?<="number": )(?P<found>\d+)')
_FOUND_WORK_FIELD = "agent_questions"

_LATE_HEADING = re.compile(r"(?P<heading>Late Working items for \d{4}-\d\d-\d\d) \((?P<count>\d+)\)")
# A test item has its name in place of its number. With its number, it has the title of a test item.
_COPIED_ITEM_LINE = re.compile(r"L\d+ (?!Validate the ).* — Late: (?:no ETA|the ETA passed)")
# The run gives a name to each of its own roles. Only a real producer keeps its ID.
_REAL_PRODUCER = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def _comparable_records(records: Mapping[str, object]) -> dict[str, object]:
    """Leave out the projections. A projection repeats an item, and the page server can write it in any operation."""
    return {name: fields for name, fields in records.items() if PurePosixPath(name).parent.name != ".list-projection"}


def _late_recipient(line: object) -> str:
    """Give the recipient of a late notice, or no text for another line."""
    if not isinstance(line, dict):
        return ""
    arguments = cast(dict[str, object], line).get("arguments")
    words = cast(list[object], arguments) if isinstance(arguments, list) else []
    for flag, key in zip(words, words[1:]):
        if flag == "--key" and isinstance(key, str) and key.startswith("list-late:"):
            return key.rpartition(":")[2]
    return ""


def _comparable_notice(line: Mapping[str, object]) -> dict[str, object]:
    """Keep the heading and the lines of the test items. The lines of the copied List change with the real List.

    A notice with a wrong count or an unknown line keeps its full text.
    """
    first, *lines = str(line.get("text", "")).split("\n")
    heading = _LATE_HEADING.fullmatch(first)
    test_lines = [text for text in lines if not _COPIED_ITEM_LINE.fullmatch(text)]
    if heading is None or int(heading["count"]) != len(lines) or any(" — Late: " not in text for text in test_lines):
        return dict(line)
    # The List reads its files in the order of the disk.
    return {**line, "text": [heading["heading"], *sorted(test_lines)]}


def _comparable_outbox(outbox: Sequence[object]) -> list[object]:
    """Put the late notices in the order of their recipients. Each other message keeps its place."""
    places = [index for index, line in enumerate(outbox) if _late_recipient(line)]
    notices = sorted((outbox[index] for index in places), key=_late_recipient)
    comparable = list(outbox)
    for index, notice in zip(places, notices):
        comparable[index] = _comparable_notice(cast(dict[str, object], notice))
    return comparable


def _copied_receipt(notice: object) -> tuple[str, dict[str, object]] | None:
    """Give the record that the List writes for a notice to a real producer with only copied items."""
    recipient = _late_recipient(notice)
    if not _REAL_PRODUCER.fullmatch(recipient):
        return None
    line = cast(dict[str, object], notice)
    # Only a correct notice with no line of a test item becomes a list with the heading alone.
    match _comparable_notice(line)["text"]:
        case [str(heading)] if cast(list[object], line["arguments"])[:2] == ["--to", recipient]:
            return f"/.late-working/{recipient}", {"text": heading.rpartition(" ")[2] + "\n"}
        case _:
            return None


def _without_copied_notices(records: Mapping[str, object], outbox: Sequence[object]
                            ) -> tuple[dict[str, object], list[object]]:
    """Leave out each notice to a real producer with only copied items, together with its record.

    The real List decides which producers get one. A notice with no record, or a record with no notice, stays.
    """
    kept_records, kept_lines = dict(records), list[object]()
    for line in outbox:
        receipt = _copied_receipt(line)
        name = next((name for name, fields in kept_records.items()
                     if receipt is not None and name.endswith(receipt[0]) and fields == receipt[1]), None)
        if name is None:
            kept_lines.append(line)
        else:
            del kept_records[name]
    return kept_records, kept_lines


def comparable(operation: Mapping[str, object]) -> dict[str, object]:
    """Give the parts of one operation without the values that the page server or the copied List decides."""
    records, outbox = operation.get("records"), operation.get("outbox")
    result = dict(operation)
    if isinstance(records, dict) and isinstance(outbox, list):
        kept_records, kept_lines = _without_copied_notices(cast(dict[str, object], records), cast(list[object], outbox))
        result["records"] = _comparable_records(kept_records)
        result["outbox"] = _comparable_outbox(kept_lines)
    return result


def _late_producers(operation: Mapping[str, object]) -> set[str]:
    outbox = operation.get("outbox")
    lines = cast(list[object], outbox) if isinstance(outbox, list) else []
    return {recipient for recipient in map(_late_recipient, lines) if _REAL_PRODUCER.fullmatch(recipient)}


def late_notes(part: str, approved: Mapping[str, object], new: Mapping[str, object]) -> list[str]:
    """Name each real producer that gets a late notice from this operation in only one report.

    This is not a difference, because the compare cannot tell a lost notice from a producer with no late item.
    """
    before, after = _late_producers(approved), _late_producers(new)
    return [f"Late notice only in {report}: {producer}, part {part}."
            for report, producers in (("approved", before - after), ("new", after - before))
            for producer in sorted(producers)]


@dataclass
class RunValues:
    """The values of one part of a run and their partners in the other run.

    Each part makes its own copy of the List. A partner is valid for the complete part, so a reference to another
    picture, request or item is a difference.
    """
    _new_ids: dict[str, str] = field(default_factory=dict, init=False)
    _approved_ids: dict[str, str] = field(default_factory=dict, init=False)
    # Each part gives its new items the next numbers, so the first distance is correct for all of them.
    _distances: list[int] = field(default_factory=list, init=False)

    def same(self, approved: object, new: object) -> bool:
        """Compare one part of an operation, for example its records or its outbox."""
        return self._same(approved, new, "")

    def distance_note(self, part: str) -> str:
        """Give the distance of the item numbers. The compare cannot tell if the distance is correct."""
        distances = ", ".join(str(distance) for distance in sorted(self._distances))
        return f"Item numbers of part {part}: " + (f"distance {distances}." if distances else "no number compared.")

    def _same(self, approved: object, new: object, key: str) -> bool:
        if isinstance(approved, dict) and isinstance(new, dict):
            old_fields, new_fields = cast(dict[str, object], approved), cast(dict[str, object], new)
            return old_fields.keys() == new_fields.keys() and all(
                self._same(value, new_fields[name], name) for name, value in old_fields.items())
        if isinstance(approved, list) and isinstance(new, list):
            old_values, new_values = cast(list[object], approved), cast(list[object], new)
            return len(old_values) == len(new_values) and all(
                self._same(old, other, key) for old, other in zip(old_values, new_values))
        if isinstance(approved, str) and isinstance(new, str):
            return self._same_text(approved, new, _FOUND_WORK_VALUE if key == _FOUND_WORK_FIELD else _RUN_VALUE)
        return approved == new

    def _same_text(self, approved: str, new: str, run_value: re.Pattern[str]) -> bool:
        old_matches, new_matches = list(run_value.finditer(approved)), list(run_value.finditer(new))
        if not old_matches and not new_matches:
            return approved == new

        def form(match: re.Match[str]) -> str:
            return f"{match['question'] or ''}<{match.lastgroup}>"

        return (run_value.sub(form, approved) == run_value.sub(form, new)
                and all(self._partners(old, other) for old, other in zip(old_matches, new_matches)))

    def _partners(self, approved: re.Match[str], new: re.Match[str]) -> bool:
        kind = str(approved.lastgroup)
        old, other = approved[kind], new[kind]
        if kind in ("titled", "found"):
            distance = int(other) - int(old)
            if distance not in self._distances:
                self._distances.append(distance)
            return distance == self._distances[0]
        return self._new_ids.setdefault(old, other) == other and self._approved_ids.setdefault(other, old) == old
