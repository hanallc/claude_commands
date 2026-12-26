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
_RUN_VALUE = re.compile("|".join((_PICTURE, _QUESTION_BACK)))

_LATE_HEADING = re.compile(r"(?P<heading>Late Working items for \d{4}-\d\d-\d\d) \((?P<count>\d+)\)")
# The run marks each line that agrees with the copied List.
_COPIED_ITEM_LINE = re.compile(r"Copied L\d+ .* — Late: (?:no ETA|the ETA passed)")
# The run gives a name to each of its own roles. Only a real producer keeps its ID.
_REAL_PRODUCER = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def _comparable_records(records: Mapping[str, object]) -> dict[str, object]:
    """Leave out the projections. A projection repeats an item, and the page server can write it in any operation."""
    return {name: fields for name, fields in records.items() if PurePosixPath(name).parent.name != ".list-projection"}


def late_recipient(line: object) -> str:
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
    places = [index for index, line in enumerate(outbox) if late_recipient(line)]
    notices = sorted((outbox[index] for index in places), key=late_recipient)
    comparable = list(outbox)
    for index, notice in zip(places, notices):
        comparable[index] = _comparable_notice(cast(dict[str, object], notice))
    return comparable


def _copied_receipt(notice: object) -> tuple[str, dict[str, object]] | None:
    """Give the record that the List writes for a notice to a real producer with only copied items."""
    recipient = late_recipient(notice)
    if not _REAL_PRODUCER.fullmatch(recipient):
        return None
    line = cast(dict[str, object], notice)
    # Only a correct notice with no line of a test item becomes a list with the heading alone.
    match _comparable_notice(line).get("text"):
        case [str(heading)] if cast(list[object], line["arguments"])[:2] == ["--to", recipient]:
            return f"keeper/list/.late-working/{recipient}", {"text": heading.rpartition(" ")[2] + "\n"}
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
        if receipt is not None and kept_records.get(receipt[0]) == receipt[1]:
            del kept_records[receipt[0]]
        else:
            kept_lines.append(line)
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
    return {recipient for recipient in map(late_recipient, lines) if _REAL_PRODUCER.fullmatch(recipient)}


def late_notes(part: str, approved: Mapping[str, object], new: Mapping[str, object]) -> list[str]:
    """Name each real producer that gets a late notice from this operation in only one report.

    Each run checks its own notices. The two copies can have different late items.
    """
    before, after = _late_producers(approved), _late_producers(new)
    return [f"Late notice only in {report}: {producer}, part {part}."
            for report, producers in (("approved", before - after), ("new", after - before))
            for producer in sorted(producers)]


@dataclass
class RunValues:
    """Pair the picture and request IDs across all operations of one part."""
    _new_ids: dict[str, str] = field(default_factory=dict, init=False)
    _approved_ids: dict[str, str] = field(default_factory=dict, init=False)

    def same(self, approved: object, new: object) -> bool:
        """Compare one field of an operation across two runs."""
        if isinstance(approved, dict) and isinstance(new, dict):
            old_fields, new_fields = cast(dict[str, object], approved), cast(dict[str, object], new)
            return old_fields.keys() == new_fields.keys() and all(
                self.same(value, new_fields[name]) for name, value in old_fields.items())
        if isinstance(approved, list) and isinstance(new, list):
            old_values, new_values = cast(list[object], approved), cast(list[object], new)
            return len(old_values) == len(new_values) and all(
                self.same(old, other) for old, other in zip(old_values, new_values))
        if isinstance(approved, str) and isinstance(new, str):
            return self._same_text(approved, new)
        return approved == new

    def _same_text(self, approved: str, new: str) -> bool:
        old_matches, new_matches = list(_RUN_VALUE.finditer(approved)), list(_RUN_VALUE.finditer(new))
        if len(old_matches) != len(new_matches):
            return False
        if not old_matches:
            return approved == new
        # Save the pairs only after the whole text agrees.
        forward: dict[str, str] = {}
        reverse: dict[str, str] = {}
        start = 0
        for old, other in zip(old_matches, new_matches):
            if old.span() != other.span() or approved[start:old.start()] != new[start:other.start()]:
                return False
            if old["question"] != other["question"] or old.lastgroup != other.lastgroup:
                return False
            kind = str(old.lastgroup)
            left, right = old[kind], other[kind]
            if (forward.setdefault(left, self._new_ids.get(left, right)) != right
                    or reverse.setdefault(right, self._approved_ids.get(right, left)) != left):
                return False
            start = old.end()
        if approved[start:] != new[start:]:
            return False
        self._new_ids.update(forward)
        self._approved_ids.update(reverse)
        return True
