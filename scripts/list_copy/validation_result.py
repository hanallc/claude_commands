"""Name the results of List operations and compare two validation reports."""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast

from scripts.production import list_records


@dataclass(frozen=True)
class NotBuilt:
    """The plan step that supplies a missing part."""
    step: str


@dataclass(frozen=True)
class OperationResult:
    name: str
    records: object
    outbox: object
    work: object
    pages: object
    failures: tuple[str, ...] = ()


_PLANNED = {"eta", "next_check", "scheduled_check", "not_before", "parked_until", "due", "deadline",
            "schedule", "start", "repeat", "exceptions"}
_ITEM_FIELDS = {"number", "item", "part_of", "related_to", "blocked_by", "items"}
_REFERENCE = re.compile(
    r"(?P<time>\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d))"
    + r"|\b(?:L|[Ii]tem )(?P<number>\d+)\b"
)


@dataclass
class Names:
    """Keep the identities of the copy and the clock reading at each operation."""
    items: dict[int, str]
    roles: dict[str, str]
    start: datetime
    _operations: list[tuple[datetime, str]] = field(default_factory=list, init=False)

    def operation(self, name: str, at: datetime) -> None:
        self._operations.append((at, name))

    def _time(self, moment: datetime, key: str) -> str:
        if key not in _PLANNED:
            for at, name in reversed(self._operations):
                if moment >= at:
                    return name
        seconds = (moment - self.start).total_seconds()
        return f"{int(seconds) if seconds.is_integer() else seconds:+}s"

    def _text(self, text: str, key: str) -> str:
        def reference(match: re.Match[str]) -> str:
            if match["time"]:
                return self._time(datetime.fromisoformat(match["time"]), key)
            return self.items.get(int(match["number"]), match[0])

        if key in _ITEM_FIELDS and text.isdecimal():
            return self.items.get(int(text), text)
        if key in _PLANNED and re.fullmatch(r"\d{4}-\d\d-\d\d", text):
            return self._time(list_records.required_time(text), key)
        if key == "eta" and "/" in text:
            return "/".join(self._text(end, key) for end in text.split("/"))
        if key == "repeat":
            text = re.sub(r"(?<=UNTIL=)\d{8}T\d{6}Z",
                          lambda match: self._time(datetime.fromisoformat(match[0]), key), text)
        if key in ("related_to", "blocked_by", "schedule", "exceptions") and text.lstrip().startswith(("[", "{")):
            fields = cast(object, json.loads(text))
            return json.dumps(self._value(fields, key), ensure_ascii=False)
        for identity, role in self.roles.items():
            text = re.sub(rf"(?<!\w){re.escape(identity)}(?!\w)", lambda match: role, text)
        return _REFERENCE.sub(reference, text)

    def normalize(self, value: object) -> object:
        """Use stable names in record paths, fields, outbox messages and work rows."""
        return self._value(value, "")

    def _outbox_line(self, fields: dict[str, object]) -> dict[str, object]:
        """Use the operation clock even when the program runs with isolated Python."""
        arguments = iter(cast(list[str], fields["arguments"]))
        kept: list[str] = []
        for word in arguments:
            kept.append(word)
            if word in ("--session-id", "--system-prompt"):
                _ = next(arguments, None)
        return {**fields, "arguments": kept, "time": self._operations[-1][1]}

    def _value(self, value: object, key: str) -> object:
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            if "program" in fields and "arguments" in fields and "time" in fields:
                fields = self._outbox_line(fields)
            result: dict[str, object] = {}
            for label, part in fields.items():
                child = key if label in ("before", "after") else label
                # An exception number identifies a run in the series.
                if key == "exceptions" and label == "number":
                    result[label] = part
                else:
                    result[self._text(str(label), "item")] = self._value(part, child)
            return result
        if isinstance(value, (list, tuple)):
            return [self._value(part, key) for part in cast(Sequence[object], value)]
        if isinstance(value, str):
            return self._text(value, key)
        if isinstance(value, datetime):
            return self._time(value, key)
        if isinstance(value, (int, float)) and key == "time":
            return self._time(datetime.fromtimestamp(value, UTC), key)
        if isinstance(value, int) and key in _ITEM_FIELDS:
            return self.items.get(value, value)
        return value


class _SavedOperation(TypedDict):
    name: str
    records: object
    outbox: object
    work: object
    pages: object
    failures: tuple[str, ...]


def write_report(folder: Path, revision: str, results: Sequence[OperationResult]) -> None:
    """Keep each missing part in its place and list it in the summary."""
    operations: list[_SavedOperation] = []
    missing: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []

    def save(name: str, path: str, value: object) -> object:
        if isinstance(value, NotBuilt):
            missing.append({"operation": name, "part": path, "step": value.step})
            return {"value": "not built", "step": value.step}
        if isinstance(value, dict):
            return {key: save(name, f"{path}.{key}", part)
                    for key, part in cast(dict[str, object], value).items()}
        if isinstance(value, (list, tuple)):
            return [save(name, f"{path}[{index}]", part)
                    for index, part in enumerate(cast(Sequence[object], value))]
        return value

    for result in results:
        name = result.name
        failures.extend({"operation": name, "detail": detail} for detail in result.failures)
        operations.append({"name": name, "records": save(name, "records", result.records),
                           "outbox": save(name, "outbox", result.outbox), "work": save(name, "work", result.work),
                           "pages": save(name, "pages", result.pages), "failures": result.failures})
    report = {"revision": revision, "count": len(results), "operations": operations, "failures": failures,
              "not_built": missing, "not_built_count": len(missing)}
    folder.mkdir(parents=True, exist_ok=True)
    _ = (folder / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read(folder: Path) -> dict[tuple[str, int], dict[str, object]]:
    report = cast(dict[str, object], json.loads((folder / "report.json").read_text(encoding="utf-8")))
    rows = cast(list[dict[str, object]], report["operations"])
    counts: Counter[str] = Counter()
    operations: dict[tuple[str, int], dict[str, object]] = {}
    for row in rows:
        name = str(row["name"])
        counts[name] += 1
        operations[name, counts[name]] = row
    return operations


def compare(approved: Path, new: Path) -> int:
    """Compare the results in run order. A revision change alone has no effect."""
    before, after = _read(approved), _read(new)
    common = [key for key in before if key in after]
    ordered = [key for key in after if key in before]
    changes: list[tuple[str, str]] = []
    for index, key in enumerate(common):
        name = key[0]
        if ordered[index] != key:
            changes.append((name, "order"))
        for part in ("records", "outbox", "work", "pages", "failures"):
            if before[key][part] != after[key][part]:
                changes.append((name, part))
    changes.extend((key[0], "removed") for key in before if key not in after)
    changes.extend((key[0], "added") for key in after if key not in before)
    for name, part in changes:
        print(f"{name}: {part}")
    return int(bool(changes))
