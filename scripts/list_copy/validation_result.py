"""Name the results of List operations and compare two validation reports."""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.list_copy.compare_rules import RunValues, comparable, late_notes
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
    refusal: str = ""


_PLANNED = {"eta", "next_check", "scheduled_check", "not_before", "parked_until", "due", "deadline",
            "schedule", "start", "repeat", "exceptions", "reasons"}
_ITEM_FIELDS = {"number", "item", "part_of", "related_to", "blocked_by", "items", "earlier"}
_TIME = r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)"
_REFERENCE = re.compile(
    rf"(?P<time>{_TIME})"
    + r"|(?P<shown>[A-Z][a-z]{2} [0-3][0-9], [0-9]{4}, [0-2][0-9]:[0-5][0-9]) (?P<zone>[+-][0-9]{2}(?:[0-9]{2})?|[A-Z]{2,5})"
    + r"|\b(?:L|[Ii]tem |[Pp]lan )(?P<number>\d+)\b"
)
_ITEM_LIST = re.compile(r"\b[Ii]tems \d+(?:, \d+)*(?: and \d+)?\b")
_WAKE_KEY = re.compile(rf"\bnot-before:(?P<number>\d+):(?P<time>{_TIME})")
# The event IDs, page requests, notices and document revisions of the List.
_HASH = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{48}|[0-9a-f]{32}|[0-9a-f]{24})(?![0-9a-f])")
# The writer adds its process number and a random word to a temporary file name.
_TEMPORARY = re.compile(r"\.\d+\.[^.\s'\"]+\.tmp\b")
_RANDOM_LABEL = re.compile(_HASH.pattern + r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")
# An item number has another value in each run. So does each hexadecimal character of a time or an ID.
_RUN_VALUE = re.compile(
    r'(?P<before>\b(?:L|[Ii]tem |[Pp]lan )|"(?:' + "|".join(sorted(_ITEM_FIELDS)) + r')\\*": \\*"?)(?P<number>\d+)\b|[0-9a-f]')


def item_numbers(words: str) -> set[int]:
    """Give the number of each item that the words name."""
    return {int(match["number"]) for match in _REFERENCE.finditer(words) if match["number"]}


@dataclass
class Names:
    """Keep the identities of the copy and the clock reading at each operation."""
    items: dict[int, str]
    roles: dict[str, str]
    start: datetime
    questions: dict[str, str] = field(default_factory=dict, init=False)
    copied_faults: set[str] = field(default_factory=set, init=False)
    # The two starts of one operation get their names from the result, because either start can win.
    runs: dict[str, str] = field(default_factory=dict, init=False)
    _requests: dict[str, str] = field(default_factory=dict, init=False)
    _operations: list[tuple[datetime, str]] = field(default_factory=list, init=False)

    def operation(self, name: str, at: datetime) -> None:
        self._operations.append((at, name))

    def _identity(self, identity: str, prefix: str = "") -> str:
        if identity not in self._requests:
            base = prefix + self._operations[-1][1]
            name = base
            index = 1
            while name in self._requests.values():
                index += 1
                name = f"{base}.{index}"
            self._requests[identity] = name
        return self._requests[identity]

    def _time(self, moment: datetime, key: str) -> str:
        seconds = (moment - self.start).total_seconds()
        # A planned time that is not a whole minute comes from the clock reading of an operation.
        if key not in _PLANNED or seconds % 60:
            for at, name in reversed(self._operations):
                if moment >= at:
                    hours = (moment - at) // timedelta(hours=1)
                    return f"{name}+{hours}h" if hours else name
        return f"{int(seconds) if seconds.is_integer() else seconds:+}s"

    def _question_text(self, text: str, key: str) -> str:
        if key == "question_registration" and text:
            registration = cast(list[object], json.loads(text))
            details = cast(dict[str, object], registration[2])
            if "review_submission" in details:
                submission = cast(dict[str, object], details["review_submission"])
                evidence = cast(dict[str, object], submission["evidence"])
                sections = cast(list[dict[str, object]], evidence.get("sections", []))
                for table in [evidence, *sections]:
                    if "rows" in table:
                        table["has_rows"] = bool(table.pop("rows"))
            text = json.dumps(registration, ensure_ascii=False)
        for number, name in self.questions.items():
            if key == "question_counter" and text.strip() == number.removeprefix("Q"):
                return text.replace(text.strip(), name)
            text = re.sub(rf"\b{re.escape(number)}\b", f"review:{name}", text)
        # The capture key starts with the draft ID. Keep that relation in the report.
        def draft(match: re.Match[str]) -> str:
            name = self._identity(match[1], "draft:")
            return name + "/" + self._identity(match[0], "capture:") if match[2] else name

        text = re.sub(r"\b(r6-[a-f0-9]{32})([a-f0-9]{32})?\b", draft, text)
        if key in ("question_registration", "filed_exchanges", "sha256", "nonce"):
            text = re.sub(r"\b(?:[a-f0-9]{64}|[a-f0-9]{32})\b",
                          lambda match: self._identity(match[0], "proof:"), text)
        if key == "item" and text.startswith((".list-exchanges/", "review-reply-proofs/")):
            text = re.sub(r"[a-f0-9]{64}", lambda match: self._identity(match[0], "file:"), text)
        if key == "saved_exchange":
            text = re.sub(r"[a-f0-9]{64}", lambda match: self._identity(match[0], "revision:"), text)
        return text

    def _text(self, text: str, key: str) -> str:
        def reference(match: re.Match[str]) -> str:
            if match["time"]:
                return self._time(datetime.fromisoformat(match["time"]), key)
            if match["shown"]:
                zone = match["zone"]
                try:
                    moment = datetime.strptime(match["shown"], "%b %d, %Y, %H:%M")
                    if zone.startswith(("+", "-")):
                        offset = zone + "00" if len(zone) == 3 else zone
                        moment = moment.replace(tzinfo=datetime.strptime(offset, "%z").tzinfo)
                    else:
                        moment = moment.replace(tzinfo=user_zone())
                        if moment.tzname() != zone:
                            return match[0]
                except ValueError:
                    return match[0]
                return self._time(moment, key)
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
        if key in ("related_to", "blocked_by", "schedule", "exceptions", "agent_questions") and text.lstrip().startswith(("[", "{")):
            fields = cast(object, json.loads(text))
            return json.dumps(self._value(fields, key), ensure_ascii=False)
        # Plan results give the item number before its title.
        text = re.sub(r"#(\d+)\b", lambda match: self.items.get(int(match[1]), match[0]), text)
        if self.questions:
            text = self._question_text(text, key)
        if "change_page.py answer-question " in text:
            text = re.sub(r"(?<= --question )\S+", lambda match: self._identity(match[0], "reply:"), text)
        if key == "request" and text and self._operations:
            identity, separator, recipient = text.partition("~")
            text = self._identity(identity) + separator + recipient
        for run, name in self.runs.items():
            text = re.sub(rf"(?<![\w-]){re.escape(run)}(?![\w-])", lambda match: name, text)
        for identity, role in self.roles.items():
            if "%252F" in text:
                text = text.replace(f"%252F{identity}%252F", f"%252F{role}%252F")
            text = re.sub(rf"(?<!\w){re.escape(identity)}(?!\w)", lambda match: role, text)
        text = re.sub(r"(?<=%252F)L(?P<number>\d+)\b",
                      lambda match: self.items.get(int(match["number"]), match[0]), text)
        text = _WAKE_KEY.sub(lambda match: f"not-before:{self.items.get(int(match['number']), match['number'])}:"
                             + self._time(datetime.fromisoformat(match["time"]), "not_before"), text)
        text = _ITEM_LIST.sub(lambda words: re.sub(
            r"\d+", lambda match: self.items.get(int(match[0]), match[0]), words[0]), text)
        text = _TEMPORARY.sub(".tmp", text)
        text = _HASH.sub(lambda match: self._identity(match[0], "id:"), text)
        return _REFERENCE.sub(reference, text)

    def normalize(self, value: object) -> object:
        """Use stable names in record paths, fields, outbox messages and work rows."""
        return self._value(value, "")

    def _stable_order(self, fields: Mapping[str, object]) -> list[tuple[str, object]]:
        """Put each label that holds a hash or a role ID last, by its content. Such a label gives another order in each run."""
        random = [entry for entry in fields.items() if _RANDOM_LABEL.search(entry[0])]
        if len(random) < 2:
            return list(fields.items())

        def stable(match: re.Match[str]) -> str:
            return match["before"] + self.items.get(int(match["number"]), "0") if match["number"] else "0"

        def content(entry: tuple[str, object]) -> str:
            text = json.dumps(entry, default=str, ensure_ascii=False)
            return _RUN_VALUE.sub(stable, _HASH.sub("", text))

        return [entry for entry in fields.items() if not _RANDOM_LABEL.search(entry[0])] + sorted(random, key=content)

    def copied_fault(self, line: Mapping[str, object]) -> bool:
        """Tell if this is a fault message of the copied List. Read the words of the program, and give no value a name."""
        arguments = cast(list[str], line["arguments"])
        if line["program"] != "send" or "review_save_bug" not in arguments:
            return False
        generations = [word.split(":")[-2] for flag, word in zip(arguments, arguments[1:])
                       if flag == "--key" and word.startswith("review-save-fault:")]
        mentions_item = any(self.items.keys() & item_numbers(word) for word in (*arguments, str(line.get("text", ""))))
        return not mentions_item and bool(self.copied_faults.intersection(generations))

    def _outbox_line(self, fields: dict[str, object]) -> dict[str, object]:
        """Use the operation clock even when the program runs with isolated Python."""
        arguments = iter(cast(list[str], fields["arguments"]))
        kept: list[str] = []
        for word in arguments:
            if kept and kept[-1] == "--key" and re.fullmatch("review:[a-f0-9]{64}", word):
                word = self._identity(word, "review:")
            elif kept and kept[-1] == "--key" and word.startswith("list-follower:"):
                prefix, _, identity = word.rpartition(":")
                word = prefix + ":" + self._identity(identity, "start:")
            elif word in self._requests:
                word = self._requests[word]
            kept.append(word)
            if word in ("--session-id", "--system-prompt"):
                _ = next(arguments, None)
        line = {**fields, "arguments": kept, "time": self._operations[-1][1]}
        if self.copied_fault(fields):
            line["copied_fault"] = True
        return line

    def _value(self, value: object, key: str) -> object:
        if isinstance(value, dict):
            fields = cast(dict[str, object], value)
            if "program" in fields and "arguments" in fields and "time" in fields:
                fields = self._outbox_line(fields)
            result: dict[str, object] = {}
            for label, part in self._stable_order(fields):
                child = key if label in ("before", "after") else label
                if label == "text" and key == "record-ids/question.water":
                    child = "question_counter"
                if label == "text" and key.startswith(".list-exchanges/") and key.endswith(".saved"):
                    child = "saved_exchange"
                # An exception number identifies a run in the series.
                # A question from the validation has a fixed request ID.
                if (key, label) in (("exceptions", "number"), ("agent_questions", "request")):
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
    refusal: str


class Report(TypedDict):
    revision: str
    count: int
    expected_count: int
    operations: list[_SavedOperation]
    failures: list[dict[str, str]]
    not_built: list[dict[str, str]]
    not_built_count: int
    background: list[object]


class PartRow(TypedDict):
    name: str
    exit_code: int
    count: int
    expected_count: int
    seconds: float


class JoinedReport(Report):
    parts: list[PartRow]


def write_report(folder: Path, revision: str, results: Sequence[OperationResult], *, expected: int) -> None:
    """Keep each missing part in its place and list it in the summary. `expected` is the number of operations of the run."""
    operations: list[_SavedOperation] = []
    background: list[object] = []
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
        part = "row" if isinstance(result.records, NotBuilt) else "records"
        outbox = save(name, "outbox", result.outbox)
        if isinstance(outbox, list):
            lines = cast(list[object], outbox)
            sent: list[object] = []
            for line in lines:
                if isinstance(line, dict):
                    fields = cast(dict[str, object], line)
                    destination = background if fields.pop("copied_fault", False) else sent
                    destination.append(fields)
                else:
                    sent.append(line)
            outbox = sent
        operations.append({"name": name, "records": save(name, part, result.records),
                           "refusal": result.refusal,
                           "outbox": outbox, "work": save(name, "work", result.work),
                           "pages": save(name, "pages", result.pages), "failures": result.failures})
    _save_report(folder, {
        "revision": revision, "count": len(results), "expected_count": expected, "operations": operations,
        "failures": failures, "not_built": missing, "not_built_count": len(missing), "background": background})


def _save_report(folder: Path, report: Report) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    write_text_atomic(folder / "report.json", json.dumps(report, indent=2, ensure_ascii=False) + "\n")


def empty_report() -> Report:
    return {"revision": "", "count": 0, "expected_count": 0, "operations": [], "failures": [], "not_built": [],
            "not_built_count": 0, "background": []}


def read_report(folder: Path) -> Report:
    """Read the report of one part. A part that ended before its first operation has an empty report."""
    path = folder / "report.json"
    if not path.exists():
        return empty_report()
    return cast(Report, json.loads(path.read_text(encoding="utf-8")))


NOT_STARTED = "The part did not start."


@dataclass(frozen=True)
class PartResult:
    """The end of one part and its report."""
    name: str
    exit_code: int
    expected_count: int
    seconds: float
    report: Report
    started: bool = True

    @classmethod
    def not_started(cls, name: str, expected: int) -> PartResult:
        return cls(name, 1, expected, 0, empty_report(), started=False)

    @property
    def count(self) -> int:
        return self.report["count"]

    @property
    def incomplete(self) -> bool:
        return self.count != self.expected_count

    def failures(self) -> list[dict[str, str]]:
        """Name the part when its operations do not explain its end."""
        if not self.started:
            return [{"operation": self.name, "detail": NOT_STARTED}]
        named = self.report["failures"]
        if not self.incomplete and (named or not self.exit_code):
            return named
        detail = f"The part ended with exit code {self.exit_code} after {self.count} of {self.expected_count} operations."
        return [*named, {"operation": self.name, "detail": detail}]


def write_joined_report(folder: Path, revision: str, parts: Sequence[PartResult]) -> None:
    """Save the operations of all parts in the given order. Without an operation there is no report."""
    if not any(part.count for part in parts):
        return
    reports = [part.report for part in parts]
    missing = [row for report in reports for row in report["not_built"]]
    joined: JoinedReport = {
        "revision": revision, "count": sum(part.count for part in parts),
        "expected_count": sum(part.expected_count for part in parts),
        "operations": [row for report in reports for row in report["operations"]],
        "failures": [row for part in parts for row in part.failures()],
        "not_built": missing, "not_built_count": len(missing),
        "background": [line for report in reports for line in report["background"]],
        "parts": [{"name": part.name, "exit_code": part.exit_code, "count": part.count,
                   "expected_count": part.expected_count, "seconds": round(part.seconds, 1)} for part in parts]}
    _save_report(folder, joined)


def _read(folder: Path) -> dict[tuple[str, int], tuple[str, dict[str, object]]]:
    """Give each operation with the name of its part. A report with no parts is one part."""
    report = cast(dict[str, object], json.loads((folder / "report.json").read_text(encoding="utf-8")))
    rows = cast(list[dict[str, object]], report["operations"])
    parts = cast(list[PartRow], report.get("parts", []))
    names = [part["name"] for part in parts for _ in range(part["count"])] or ["all"] * len(rows)
    counts: Counter[str] = Counter()
    operations: dict[tuple[str, int], tuple[str, dict[str, object]]] = {}
    for part_name, row in zip(names, rows, strict=True):
        name = str(row["name"])
        counts[name] += 1
        operations[name, counts[name]] = part_name, row
    return operations


class Comparison(NamedTuple):
    differences: list[str]  # "operation: part"
    notes: list[str]        # for the reader; a note is not a difference


def compare_reports(approved: Path, new: Path) -> Comparison:
    """Compare the results in run order. A revision change alone has no effect."""
    before, after = _read(approved), _read(new)
    # Each part makes its own copy of the List, so its run values have their own partners.
    run_values: defaultdict[tuple[str, str], RunValues] = defaultdict(RunValues)
    common = [key for key in before if key in after]
    ordered = [key for key in after if key in before]
    changes: list[tuple[str, str]] = []
    # More than one operation of a part can name the same producer.
    late: dict[str, None] = {}
    for index, key in enumerate(common):
        name = key[0]
        if ordered[index] != key:
            changes.append((name, "order"))
        (approved_part, approved_row), (new_part, new_row) = before[key], after[key]
        partners = run_values[approved_part, new_part]
        late.update(dict.fromkeys(late_notes(approved_part, approved_row, new_row)))
        approved_fields, new_fields = comparable(approved_row), comparable(new_row)
        for part in ("records", "outbox", "work", "pages", "failures", "refusal"):
            if not partners.same(approved_fields.get(part, ""), new_fields.get(part, "")):
                changes.append((name, part))
    changes.extend((key[0], "removed") for key in before if key not in after)
    changes.extend((key[0], "added") for key in after if key not in before)
    return Comparison([f"{name}: {part}" for name, part in changes], list(late) or ["Late notices: no such producer."])


def compare(approved: Path, new: Path) -> int:
    """Print the differences. The notes go to the error stream, so the output holds only differences."""
    differences, notes = compare_reports(approved, new)
    for line in differences:
        print(line)
    for line in notes:
        print(line, file=sys.stderr)
    return int(bool(differences))
