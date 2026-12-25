"""Write the page that shows a full run on a sealed copy before the move to the new work queue."""
from __future__ import annotations

import html
import json
import math
import re
import shlex
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from urllib.parse import quote

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import shown_time
from scripts.list_copy.validation_result import NotBuilt
from scripts.list_copy.validation_words import NAMED, failure_sentence, must_refuse, operation_sentence
from scripts.production.footer_counts import plural
from scripts.review_links import console_theme, page_frame


class PartResult(TypedDict):
    key: str                 # "cutover" (b), "recovery" (b), "owner_move" (c), "role" (d), "follow_up" (e)
    state: str               # "passed", "failed" or "not run"
    seconds: float | None
    failures: list[str]


class StopStep(TypedDict):
    step: int                # cutover step 2 to 7
    name: str
    limit_seconds: float | None      # only the first step has a fixed limit; None there: the measurement is missing
    measured_seconds: float | None   # None: the measurement is missing


class LostBlocked(TypedDict):
    number: int
    title: str
    after: list[int]
    next_step: str


class OwnerMove(TypedDict):
    owner: str
    entries: int
    kept: int
    dropped: list[str]       # the words and the reason of each dropped entry
    marked_by_run: int       # entries that the owner did not mark; the run marked them "keep"
    made: list[int]          # numbers of the new items


class StayingFault(TypedDict):
    """A fault that the move does not repair."""
    number: int
    title: str
    time: str                # the page shows it as it is


class Picture(TypedDict):
    file: str
    caption: str


class FullRun(TypedDict):
    revision: str
    started: str             # ISO time
    ended: str               # empty: the run ended early
    parts: list[PartResult]  # always the five keys, in this order
    stop: list[StopStep]     # always steps 2 to 7
    restore_seconds: float | None    # from the recovery rehearsal only
    change_counts: dict[str, int]    # reason name of the cutover tool: count
    lost_blocked: list[LostBlocked]
    watched: list[WatchedItem]       # item 2592
    owner_moves: list[OwnerMove]
    stays: list[StayingFault]
    producer: str            # the producer that gets the Go; empty: not known
    pictures: list[Picture]
    recording: str           # file name; empty: no recording
    recording_failure: str
    outbox: str              # file name of the outbox of parts b to e


class WatchedItem(TypedDict):
    number: int
    title: str
    result: str              # what the cutover did with the item, in plain words
    cause: str               # the field values that caused it


class SentMessage(TypedDict):
    program: str
    arguments: list[str]
    text: str


class ListOperation(TypedDict):
    name: str
    records: object
    outbox: list[SentMessage]
    work: object
    pages: object
    failures: list[str]
    refusal: str


class OperationFailure(TypedDict):
    operation: str
    detail: str


class MissingPart(TypedDict):
    operation: str
    part: str                # "row": the full operation is not built
    step: str


class ListPart(TypedDict):
    """One of the processes that run the List operations at the same time. Its end is in the failures of the report."""
    name: str
    count: int
    expected_count: int
    seconds: float


class ListReport(TypedDict):
    revision: str
    count: int                        # the operations with a result, also after a time limit
    expected_count: NotRequired[int]  # the operations of the list; an old report does not have it
    parts: NotRequired[list[ListPart]]  # an old report does not have it
    differences: NotRequired[list[str]]  # "operation: part" from the compare; absent without a compare
    operations: list[ListOperation]
    failures: list[OperationFailure]
    not_built: list[MissingPart]
    background: list[SentMessage]


ChangeClass = TypedDict("ChangeClass", {
    "class": str,
    "count": int,
    "permitted": bool,       # a difference of this class is not a failure
    "examples": list[str],
})


class ChangeCheck(TypedDict):
    """The compare of the shown state of each change with the view before the changes moved. Another command writes it."""
    time: str                # ISO text with the zone
    total: int
    total_before: int        # the number of changes in the view before the move
    different: int           # without the permitted differences
    permitted: int
    after_move: int          # differences on items that changed after the move
    classes: list[ChangeClass]


@dataclass(frozen=True)
class Problem:
    fault: str               # the page removes the tool part from the main line
    sentence: str            # what the run tried, or the counts; empty if the fault says all
    source: str


# Part 1 is the List operations.
PARTS = {
    "cutover": (2, "The move to the new work queue"),
    "recovery": (3, "The return to the old List"),
    "owner_move": (4, "The owner review and the owner move"),
    "role": (5, "One item from start to Delivered"),
    "follow_up": (6, "The daily follow-up"),
}
TRIED = {
    "cutover": "Move the List to the new work queue.",
    "recovery": "Put the old List back.",
    "owner_move": "Review the queue of each owner and move its entries.",
    "role": "Take one item from start to Delivered.",
    "follow_up": "Do the daily follow-up.",
}
CHANGES = {
    "FIRST_STEP": "Items that get their first step",
    "AFTER_RUN": "Scheduled items that go to the queue",
    "LINK_MARK": "Items that lose Blocked",
    "QUESTION_WORKING": "Questions to you that become Working",
}
CHECK_PART = re.compile(r"(?:pages(?:\.[\w.-]+)?|records|items|outbox|action|work|words): ")
# The first line after the last indented lines of a Python traceback.
CRASH = re.compile(r'^  File ".*\n(?: .*\n)*(\S.*)', re.MULTILINE)
TOOL_PART = re.compile(r"(?:[\w.-]+: )?(\S+)\.py \S+ ended with -?\d+: (?=stderr: |stdout: )")
# A tool that ends with 0 gives its errors without the program and the exit code.
TOOL_NAME = re.compile(r"^[a-z]+(?:_[a-z]+)+: ")
# The start of the cause of a failed recording, and its plain words.
RECORDING_CAUSES = (
    (re.compile(r"^ffmpeg failed"), "The program that makes the video failed"),
    (re.compile(r"^Command .* timed out after"), "The program that makes the video did not end after"),
)
MESSAGES = {"send": "Messages to agents", "pushover": "Phone alerts"}
TITLE = "Move the List to the new work queue?"
EMPTY_LIST_REPORT = ListReport(revision="", count=0, operations=[], failures=[], not_built=[], background=[])
EMPTY_FULL_RUN = FullRun(
    revision="", started="", ended="",
    parts=[PartResult(key=key, state="not run", seconds=None, failures=[]) for key in PARTS],
    stop=[StopStep(step=step, name="Name missing", limit_seconds=None, measured_seconds=None) for step in range(2, 8)],
    restore_seconds=None, change_counts={}, lost_blocked=[], watched=[], owner_moves=[], stays=[], producer="", pictures=[],
    recording="", recording_failure="", outbox="",
)
EMPTY_CHANGE_CHECK = ChangeCheck(time="", total=0, total_before=0, different=0, permitted=0, after_move=0, classes=[])

STYLE = """
main{max-width:1124px}
main,main *{overflow-wrap:anywhere}
section{margin-top:32px}
h2{font-size:20px;line-height:1.3;margin:0 0 12px}
h3{font-size:15px;line-height:1.4;margin:0 0 8px}
p{margin:0 0 8px}
ul{margin:0;padding-left:20px}
code,pre{font:13px/1.5 ui-monospace,monospace}
pre{white-space:pre-wrap;margin:4px 0 0}
.card{padding:16px}
.card>:last-child{margin-bottom:0}
.card>table:first-child th{padding-top:0}
.lead{text-wrap:balance;font-size:18px;line-height:1.5;margin-top:12px}
.verdict{font-size:18px;font-weight:600;margin-top:12px}
.good{color:var(--room)}.bad{color:var(--error)}.warn{color:var(--warning)}
.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:16px}
.pair>.card{margin:0}
.number{font-size:26px;font-weight:700;line-height:1.25}
table{width:100%;table-layout:fixed;border-collapse:collapse;font-size:14px}
th,td{padding:8px 12px 8px 0;text-align:left;vertical-align:top;border-top:1px solid var(--line)}
th{border-top:0;color:var(--ink-3);font-size:13px;font-weight:600}
details{border-top:1px solid var(--line);padding:8px 0}
summary{cursor:pointer}
.first{box-sizing:border-box;min-height:100vh;padding-bottom:32px}
.group{margin-top:0}
.group>details{padding:12px 0}
.group>details[open]>summary{margin-bottom:12px}
.group>details>summary>h3{display:inline;font-size:16px}
.card>details:only-child{border-top:0;padding:0}
.step{color:var(--ink-3);font-size:13px}
dl,dd{margin:0}
dl{font-size:13px}
dl>div{display:flex;gap:8px;padding:2px 0}
dl>.nested{display:block}
.nested>dd{padding-left:16px}
dt{color:var(--ink-2);font-weight:600}
dl>div:not(.nested)>dt{flex:0 1 auto;max-width:40%}
dl>div:not(.nested)>dd{flex:1;min-width:0;white-space:pre-wrap}
figure{margin:0}
figure img,video{display:block;width:100%;height:auto;border:1px solid var(--line);border-radius:8px}
figcaption{margin-top:8px;color:var(--ink-2);font-size:14px}
"""


def _load[Saved](path: Path, empty: Saved, show: Callable[[Saved], str]) -> Saved:
    """Give the empty value for a file that is absent or damaged. The page cannot show a damaged file."""
    if not path.is_file():
        return empty
    try:
        saved = cast(Saved, json.loads(path.read_text(encoding="utf-8")))
        _ = show(saved).encode("utf-8")
    except (LookupError, TypeError, ValueError, AttributeError, OverflowError):
        return empty
    return saved


def _lost_file(path: Path, words: str) -> str:
    return f"The file {path.name}{' is damaged' if path.is_file() else ''}. {words}"


def _section(title: str, *content: str) -> str:
    return f"<section><h2>{html.escape(title)}</h2>{''.join(content)}</section>"


def _group(title: str, *content: str, failed: bool = False) -> str:
    """Render one part of the details. It is open only if it has a failure."""
    return f'<section class="group">{_fold(f"<h3>{html.escape(title)}</h3>", "".join(content), opened=failed)}</section>'


def _card(*content: str) -> str:
    return f'<div class="card">{"".join(content)}</div>'


def _text(words: str, style: str = "") -> str:
    return f'<p class="{style}">{html.escape(words)}</p>' if style else f"<p>{html.escape(words)}</p>"


def _plain(words: str) -> str:
    """Remove the name of the check. Of the text of a tool, keep its last error. Without an error, keep its other text."""
    if check := CHECK_PART.match(words):
        words = words[check.end():]
    tool = TOOL_PART.match(words)
    if not tool:
        return TOOL_NAME.sub("", words)
    output = words[tool.end():].removeprefix("stderr: ")
    parts = re.split(r"(?m)^stdout: ", output, maxsplit=1)
    if crashes := cast(list[str], CRASH.findall(parts[0])):
        return crashes[-1]
    name = f"{tool[1]}: "
    errors = [line for line in output.splitlines() if line.startswith(name)]
    return errors[-1].removeprefix(name) if errors else parts[-1]


def _named(sentence: str, name: str) -> str:
    return f'{html.escape(sentence)} <span class="step">{html.escape(name)}</span>'


def _list(words: Iterable[str]) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(word)}</li>" for word in words) + "</ul>"


def _table(widths: Mapping[str, int], rows: Iterable[Sequence[str]]) -> str:
    """Render HTML cells below headings. Each width is a percentage."""
    columns = "".join(f'<col style="width:{width}%">' for width in widths.values())
    headings = "".join(f"<th>{html.escape(heading)}</th>" for heading in widths)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><colgroup>{columns}</colgroup><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table>"


def _fold(summary: str, content: str, *, opened: bool = False) -> str:
    return f"<details{' open' if opened else ''}><summary>{summary}</summary>{content}</details>"


def _duration(seconds: float) -> str:
    """Round up to a full second, so a limit is never too low."""
    minutes, rest = divmod(math.ceil(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{value} {unit}" for value, unit in ((hours, "h"), (minutes, "min"), (rest, "s")) if value]
    return " ".join(parts) or "0 s"


def _measurement(seconds: float | None) -> str:
    return '<span class="warn">Missing</span>' if seconds is None else _duration(seconds)


def _stop_time(full: FullRun) -> float | None:
    """Add the fixed limit and the time of each other step, as the page shows them. One missing value makes the sum missing."""
    times = [step["measured_seconds"] if index else step["limit_seconds"] for index, step in enumerate(full["stop"])]
    known = [math.ceil(time) for time in times if time is not None]
    return sum(known) if times and len(known) == len(times) else None


def _shown_step(step: StopStep) -> int:
    """The page numbers the steps of the stop from 1."""
    return step["step"] - 1


def _missing_measurements(full: FullRun) -> list[str]:
    missing = [f"The limit of step {_shown_step(step)}, {step['name']}. The time of the stop needs it."
               for step in full["stop"][:1] if step["limit_seconds"] is None]
    if full["restore_seconds"] is None:
        missing.append("The time to put the old List back. You need it if the new List fails after Go.")
    missing.extend(f"The time in this run of step {_shown_step(step)}, {step['name']}. It shows how long the step took."
                   for step in full["stop"] if step["measured_seconds"] is None)
    return missing


def _unfinished(report: ListReport) -> list[str]:
    """Name each operation of the fixed list that has no result."""
    finished = {operation["name"] for operation in report["operations"]}
    return [operation.name for operation in NAMED.values()
            if not isinstance(operation.action, NotBuilt) and operation.name not in finished]


def _timed_out(report: ListReport) -> int:
    return sum(any(failure.startswith("Operation exceeded") for failure in operation["failures"])
               for operation in report["operations"])


def _progress(report: ListReport) -> tuple[int, int]:
    """Give the number of completed operations and the number of the list."""
    if "expected_count" in report:
        return report["count"] - _timed_out(report), report["expected_count"]
    total = sum(not isinstance(operation.action, NotBuilt) for operation in NAMED.values())
    return total - len(_unfinished(report)) - _timed_out(report), total


def _differences(report: ListReport) -> list[Problem]:
    """Give one failure for all differences from the approved report."""
    operations: dict[str, list[str]] = {}
    for line in report.get("differences", []):
        name, _, part = line.rpartition(": ")
        operations.setdefault(name, []).append(part)
    if not operations:
        return []
    words = f"{plural(len(operations), 'List operation')} {'is' if len(operations) == 1 else 'are'}"
    return [Problem(f"{words} different from the approved report.", "",
                    "; ".join(f"{name}: {', '.join(parts)}" for name, parts in operations.items()))]


def _list_problems(report: ListReport) -> list[Problem]:
    early = {part["name"] for part in report.get("parts", []) if part["count"] < part["expected_count"]}
    problems = [Problem(failure["detail"], failure_sentence(failure["operation"], early=failure["operation"] in early),
                        failure["operation"]) for failure in report["failures"]]
    completed, total = _progress(report)
    # A report with parts has a failure for each part that ended early.
    if not report.get("parts") and completed + _timed_out(report) < total:
        names = ", ".join(_unfinished(report))
        problems.append(Problem("Some List operations have no result.",
                                f"{completed} of {total} operations completed." + (f" No result: {names}" if names else ""),
                                "The List operations"))
    return problems + _differences(report)


def _problems(report: ListReport, full: FullRun) -> list[Problem]:
    problems = _list_problems(report)
    for part in full["parts"]:
        tried, (number, name) = TRIED[part["key"]], PARTS[part["key"]]
        source = f"part {number}, {name}"
        problems.extend(Problem(detail, f"{tried} This failed.", source) for detail in part["failures"])
        if not part["failures"] and part["state"] != "passed":
            problems.append(Problem("This part did not run." if part["state"] == "not run"
                                    else "This part failed and gave no reason.", tried, source))
    return problems


def _change_problems(check: ChangeCheck) -> list[Problem]:
    """Give one failure for a different number of changes, and one for all differences."""
    total, before, different = check["total"], check["total_before"], check["different"]
    failures: list[str] = []
    if total != before:
        failures.append(f"The check found {plural(total, 'change')}, but the view before the move has {before}.")
    if different > 0:
        failures.append(f"The state of the changes has {plural(different, 'difference')} from the view before the move.")
    return [Problem(failure, "", "The state of each change") for failure in failures]


def _recording_exists(folder: Path, full: FullRun) -> bool:
    return bool(full["recording"]) and (folder / full["recording"]).is_file()


def _recording_cause(full: FullRun) -> str:
    """Give the first line of the cause in plain words. The group of the recording shows the full text."""
    cause = "".join(full["recording_failure"].strip().splitlines()[:1]).rstrip(" :.")
    for start, words in RECORDING_CAUSES:
        cause = start.sub(words, cause)
    return f" The cause: {cause}." if cause else ""


def _missing_files(folder: Path, full: FullRun) -> list[str]:
    missing = [f"The picture {picture['file']}: {picture['caption']}" for picture in full["pictures"]
               if not (folder / picture["file"]).is_file()]
    if not full["pictures"]:
        missing.append("The pictures. They show the pages after the move.")
    if not _recording_exists(folder, full):
        missing.append("The recording. It shows the pages after the move." + _recording_cause(full))
    elif full["recording_failure"]:
        missing.append("A part of the recording. It shows the pages after the move." + _recording_cause(full))
    return missing


def _passed(full: FullRun, key: str) -> bool:
    return any(part["key"] == key and part["state"] == "passed" for part in full["parts"])


def _part_failed(full: FullRun, key: str) -> bool:
    """Tell if the page shows a failure of the part. A part that did not run is also a failure."""
    return any(part["key"] == key and (part["state"] != "passed" or bool(part["failures"])) for part in full["parts"])


def _missing_results(report: ListReport, full: FullRun) -> list[str]:
    """Name each empty result of a passed part and the count of the parts that are not built."""
    missing: list[str] = []
    if report["not_built"]:
        missing.append(f"{plural(len(report['not_built']), 'result')} of the List operations. Part 1 cannot check this yet.")
    if "differences" not in report:
        missing.append("The compare of the List operations with the approved report")
    if _passed(full, "cutover"):
        if not full["change_counts"]:
            missing.append("The counts of the changes. They show how many items the move changes.")
        if not full["watched"]:
            missing.append("The watched items. They show what the move does with these items.")
        missing.extend(f"The cause of the result of item {item['number']}. It shows why the move gives this result."
                       for item in full["watched"] if not item["cause"])
    if _passed(full, "owner_move") and not full["owner_moves"]:
        missing.append("The owner moves. They show which queue entries part 4 keeps and drops.")
    if not full["stays"]:
        missing.append("The faults that stay after Go. The run got no list of these faults.")
    missing.extend(f"The title or the planned repair of item {fault['number']}. The list of the faults that stay needs it."
                   for fault in full["stays"] if not fault["title"] or not fault["time"])
    if not full["producer"]:
        missing.append("The name of the producer that gets the Go. The run could not read it.")
    return missing


def _time(moment: str) -> str:
    return shown_time(datetime.fromisoformat(moment), labeled=True) if moment else "not known"


def _heading(report: ListReport, full: FullRun, problems: Sequence[Problem], missing: Sequence[str]) -> str:
    ready = not problems and not missing and bool(full["ended"])
    verdict = "Ready for your Go." if ready else (
        f"Not ready for Go: {plural(len(problems), 'failure')}, {plural(len(missing), 'missing result')}."
        + ("" if full["ended"] else " The run ended early."))
    style = "good" if ready else "warn" if not problems and full["ended"] else "bad"
    completed, total = _progress(report)
    proof = f"The test of the move passed: {completed} of {total} operations. The details are below."
    proposal = ("With the new work queue, each item shows the step of its work, "
                + "and you start work with the buttons Work on now and Add to queue.")
    return (f'<h1 class="page-title">{html.escape(TITLE)}</h1>'
            + _text(proposal, "lead")
            + _text(verdict, f"verdict {style}")
            + (_text(proof, "note") if ready else ""))


def _failures(problems: Sequence[Problem], missing: Sequence[str]) -> str:
    def card(problem: Problem) -> str:
        plain = _plain(problem.fault)
        tool = f": {problem.fault}" if plain != problem.fault else ""
        return _card(f'<h3 class="bad">{html.escape(plain)}</h3>', _text(problem.sentence) if problem.sentence else "",
                     _text(problem.source + tool, "step"))

    return ((_section("Failures", *map(card, problems)) if problems else "")
            + (_section("Missing results", _card(_list(missing))) if missing else ""))


def _go(full: FullRun) -> str:
    time = _stop_time(full)
    stop = (_text("The List stops. The page cannot give the time, because a measurement is missing.", "warn") if time is None
            else _text("The List stops for about") + f'<p class="number">{_duration(time)}</p>')
    return _section("If you say Go", _card(stop, _text("Then it starts again with the new work queue.")))


def _stays(full: FullRun) -> str:
    content = _table({"Item": 10, "Title": 65, "Planned repair": 25}, (
        (str(fault["number"]), html.escape(fault["title"]), html.escape(fault["time"])) for fault in full["stays"]
    )) if full["stays"] else _text("The run got no list of these faults.", "warn")
    return _section("Faults that stay after Go", _card(content))


def _answer(full: FullRun) -> str:
    name = full["producer"]
    return _section("Your answer", _card(
        _text(f"Tell {name} Go or No in the {name} tab." if name else "Tell the producer Go or No."),
        _text("If you say No, nothing changes. The List continues as it is now.")))


def _run_facts(report: ListReport, full: FullRun) -> str:
    revision = full["revision"] or report["revision"]
    return _group("The test run", _card(
        _text(f"Revision {revision[:10] or 'not known'}"),
        _text(f"Start: {_time(full['started'])}. End: {_time(full['ended'])}.")))


def _stop_steps(full: FullRun) -> str:
    steps = _table({"Step": 10, "Name": 46, "Limit": 22, "Time in this run": 22}, (
        (str(_shown_step(step)), html.escape(step["name"]),
         "" if index else _measurement(step["limit_seconds"]),
         _measurement(step["measured_seconds"])) for index, step in enumerate(full["stop"])))
    return _group("The steps of the stop", _card(
        _text("Step 1 has a fixed limit. The other steps use their time in this run, so the stop can be longer."),
        _text("Actions that wait during the stop apply when the List starts again."), steps),
        failed=_part_failed(full, "cutover"))


def _restore(full: FullRun) -> str:
    return _group("The time to put the old List back", _card(
        f'<p class="number">{_measurement(full["restore_seconds"])}</p>',
        _text("Use it if the new List fails after Go."),
        _text("This time comes from a separate test. It is not part of the stop.")), failed=_part_failed(full, "recovery"))


def _parts(report: ListReport, full: FullRun) -> str:
    completed, total = _progress(report)
    state = ("not run" if not report["operations"] and not report["failures"] and not report.get("parts") else
             "failed" if _list_problems(report) else
             "not complete" if report["not_built"] else "passed")
    styles = {"passed": "good", "failed": "bad", "not run": "warn", "not complete": "warn"}

    def row(number: int, name: str, state: str, duration: str) -> tuple[str, str, str, str]:
        return str(number), html.escape(name), f'<span class="{styles[state]}">{state.capitalize()}</span>', duration

    seconds = [part["seconds"] for part in report.get("parts", [])]
    rows = [row(1, "The List operations", state, _duration(max(seconds)) if seconds else "Not recorded")]
    rows.extend(row(*PARTS[part["key"]], part["state"],
                    "Not recorded" if part["seconds"] is None else _duration(part["seconds"])) for part in full["parts"])
    early = "" if full["ended"] else _text("The run ended early.", "bad")
    names = _unfinished(report) if seconds and report["count"] < total else []
    unfinished = _text(f"No result: {', '.join(names)}") if names else ""
    return _group("The six parts", _card(
        early, _text(f"Completed operations: {completed} of {total}.") if total else "", unfinished,
        _table({"Part": 10, "Name": 46, "Result": 22, "Time": 22}, rows)),
                  failed=bool(_problems(report, full)) or not full["ended"])


def _refused(operation: ListOperation) -> bool:
    """Tell if the run got a refusal that the List must give. Other operations can also have an answer."""
    listed = NAMED.get(operation["name"])
    return bool(operation["refusal"]) and listed is not None and must_refuse(listed.action)


def _refusals(report: ListReport) -> str:
    refused = [operation for operation in report["operations"] if _refused(operation)]
    content = _table({"Operation": 40, "Reason": 60}, (
        (_named(operation_sentence(operation["name"]), operation["name"]), html.escape(_plain(operation["refusal"])))
        for operation in refused))
    if len(refused) > 10:
        content = _fold(plural(len(refused), "refusal"), content)
    return _group("Expected refusals", _card(
        _text("The List must refuse these actions."), content) if refused else _card(_text("There are no expected refusals.")))


def _incomplete(full: FullRun, key: str) -> str:
    """Warn that the facts of a part can be incomplete."""
    return "" if _passed(full, key) else _text("This part did not pass, so these facts can be incomplete.", "warn")


def _numbers(numbers: Iterable[int]) -> str:
    return ", ".join(map(str, numbers)) or "None"


def _changes(full: FullRun) -> str:
    content = _table({"Change": 78, "Count": 22}, (
        (html.escape(CHANGES.get(reason, reason)), str(count)) for reason, count in full["change_counts"].items()
    )) if full["change_counts"] else _text("There are no counts of changes.")
    return _group("What the move to the new work queue changes", _card(_incomplete(full, "cutover"), content),
                  failed=_part_failed(full, "cutover"))


def _lost_blocked(full: FullRun) -> str:
    items = full["lost_blocked"]
    count = ("There is no result for this list." if not items and not full["change_counts"] else
             "No item loses Blocked in this run." if not items else
             f"{plural(len(items), 'item')} {'loses' if len(items) == 1 else 'lose'} Blocked in the move.")
    content = _table({"Item": 10, "Title": 36, "Waited for items": 16, "Next step": 38}, (
        (str(item["number"]), html.escape(item["title"]), _numbers(item["after"]), html.escape(item["next_step"]))
        for item in items)) if items else ""
    return _group("Items that lose Blocked", _card(
        _incomplete(full, "cutover"), _text(count), content), failed=_part_failed(full, "cutover"))


def _watched(full: FullRun) -> str:
    content = _table({"Item": 10, "Title": 30, "Result": 30, "Cause": 30}, (
        (str(item["number"]), html.escape(item["title"]), html.escape(item["result"]), html.escape(item["cause"]))
        for item in full["watched"])) if full["watched"] else _text("There is no result for a watched item.")
    note = _text("These items gave a surprising result in an earlier test of the move. "
                 + "The report shows what the move does with each one.")
    return _group("Watched items", _card(note, _incomplete(full, "cutover"), content), failed=_part_failed(full, "cutover"))


def _change_states(check: ChangeCheck) -> str:
    title = "The state of each change"
    if check is EMPTY_CHANGE_CHECK:
        return _group(title, _card(_text("There is no result of this check.")))
    problems = _change_problems(check)
    result = "".join(_text(problem.fault, "bad") for problem in problems) or _text("The check found no failure.")
    others = "".join(_text(f"{words}: {count}. They are not a failure.") for words, count in (
        ("Permitted differences", check["permitted"]),
        ("Differences on items that changed after the move", check["after_move"])) if count > 0)
    classes = _table({"Class": 46, "Count": 10, "Result": 14, "Examples": 30}, (
        (html.escape(row["class"]), html.escape(str(row["count"])), "Permitted" if row["permitted"] else "Different", _list(row["examples"]))
        for row in check["classes"])) if check["classes"] else ""
    return _group(title, _card(
        _text(f"The check compared the shown state of {plural(check['total'], 'change')} with the view before the move."),
        _text(f"Time of the check: {_time(check['time'])}."), result, others, classes), failed=bool(problems))


def _checked_states(check: ChangeCheck) -> str:
    """Render the group. Raise an error for a file that is not a correct result of the check."""
    if not isinstance(cast(object, check["classes"]), list):
        raise TypeError("The classes are not a list.")
    counts: list[object] = [check["total"], check["total_before"], check["different"], check["permitted"], check["after_move"],
                            *(row["count"] for row in check["classes"])]
    if any(isinstance(count, bool) or not isinstance(count, int) or count < 0 for count in counts):
        raise ValueError("A count is not a whole number of 0 or more.")
    if not check["total"] or not check["total_before"]:
        raise ValueError("The check compared no changes.")
    marks: list[object] = [row["permitted"] for row in check["classes"]]
    if not all(isinstance(mark, bool) for mark in marks):
        raise ValueError("A class does not show if it is permitted.")
    permitted = sum(row["count"] for row in check["classes"] if row["permitted"])
    different = sum(row["count"] for row in check["classes"] if not row["permitted"])
    if (different, permitted) != (check["different"], check["permitted"]):
        raise ValueError("The counts of the classes do not add up.")
    if datetime.fromisoformat(check["time"]).utcoffset() is None:
        raise ValueError("The time has no zone.")
    return _change_states(check)


def _owner_moves(full: FullRun) -> str:
    content = _table({"Owner": 16, "Entries": 9, "Kept": 9, "Kept by the run": 14, "Dropped": 34, "New items": 18}, (
        (html.escape(move["owner"]), str(move["entries"]), str(move["kept"]), str(move["marked_by_run"]),
         _list(move["dropped"]) if move["dropped"] else "None", _numbers(move["made"]))
        for move in full["owner_moves"])) if full["owner_moves"] else _text("There is no owner move.")
    note = _text("The run kept each entry that its owner did not mark.") if full["owner_moves"] else ""
    return _group("Owner moves", _card(_incomplete(full, "owner_move"), note, content), failed=_part_failed(full, "owner_move"))


def _value(value: object) -> str:
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        if fields.get("value") == "not built":
            return f'<span class="step">not built, plan step {html.escape(str(fields["step"]))}</span>'
        rows = ""
        for key, part in fields.items():
            shown = _value(part)
            style = ' class="nested"' if shown.startswith(("<dl>", "<ul>")) else ""
            rows += f"<div{style}><dt>{html.escape(key)}</dt><dd>{shown}</dd></div>"
        return f"<dl>{rows}</dl>" if rows else "Nothing"
    if isinstance(value, list):
        rows = "".join(f"<li>{_value(part)}</li>" for part in cast(list[object], value))
        return f"<ul>{rows}</ul>" if rows else "Nothing"
    return html.escape(str(value)) if value not in (None, "") else "Empty"


def _operation(operation: ListOperation) -> str:
    refused = _refused(operation)
    result = (' <span class="bad">failed</span>' if operation["failures"] else
              ' <span class="warn">refused as expected</span>' if refused else "")
    answer = _text(f"Answer: {_plain(operation['refusal'])}") if operation["refusal"] and not refused else ""
    parts = {"Records": operation["records"], "Pages": operation["pages"], "Work": operation["work"],
             "Outbox": operation["outbox"]}
    return _fold(_named(operation_sentence(operation["name"]), operation["name"]) + result, answer + _value(parts))


def _operations(report: ListReport) -> str:
    absent = {part["operation"]: part["step"] for part in report["not_built"] if part["part"] == "row"}
    groups: dict[str, list[ListOperation]] = {}
    for operation in report["operations"]:
        groups.setdefault(operation["name"].partition(".")[0], []).append(operation)

    def failed(operations: Iterable[ListOperation]) -> int:
        return sum(bool(operation["failures"]) for operation in operations)

    cards: list[str] = []
    for table, operations in sorted(groups.items(), key=lambda group: not failed(group[1])):
        built = sorted((operation for operation in operations if operation["name"] not in absent),
                       key=lambda operation: not operation["failures"])
        failures = failed(operations)
        steps: dict[str, list[str]] = {}
        for operation in operations:
            if step := absent.get(operation["name"]):
                steps.setdefault(step, []).append(operation["name"])
        missing = "".join(_text(f"Part 1 cannot do these operations before plan step {step}: {', '.join(names)}", "step")
                          for step, names in steps.items())
        counts = plural(len(built), "operation")
        if failures:
            counts += f", {failures} failed"
        if len(built) < len(operations):
            counts += f", {len(operations) - len(built)} not built"
        cards.append(_card(_fold(f"<b>{html.escape(table.replace('_', ' ').capitalize())}: {counts}</b>",
                                 "".join(map(_operation, built)) + missing, opened=bool(failures))))
    return _group("The List operations", "".join(cards) or _card(_text("No operation has a result.")),
                  failed=bool(_list_problems(report)))


def _pictures(folder: Path, full: FullRun) -> str:
    figures: list[str] = []
    for picture in full["pictures"]:
        address = quote(picture["file"], safe="")
        caption = html.escape(picture["caption"])
        image = (f'<a href="{address}"><img src="{address}" alt="{caption}"></a>' if (folder / picture["file"]).is_file()
                 else _text(f"The picture {picture['file']} is missing.", "warn"))
        figures.append(_card(f"<figure>{image}<figcaption>{caption}</figcaption></figure>"))
    recording = ""
    exists = _recording_exists(folder, full)
    if full["recording_failure"]:
        recording = _text(f"The recording {'is not complete' if exists else 'failed'}. {full['recording_failure']}",
                          "warn" if exists else "bad")
    if exists:
        recording += f'<video controls preload="metadata" src="{quote(full["recording"], safe="")}"></video>'
    elif full["recording"]:
        recording += _text(f"The recording {full['recording']} is missing.", "warn")
    return _group("Pictures and recording",
                  f'<div class="pair">{"".join(figures)}</div>' if figures else _card(_text("There are no pictures.")),
                  _card("<h3>Recording</h3>", recording or _text("There is no recording.", "warn")))


def _messages(messages: Sequence[SentMessage]) -> str:
    return "<ul>" + "".join(
        f"<li><code>{html.escape(shlex.join([message['program'], *message['arguments']]))}</code>"
        + (f"<pre>{html.escape(message['text'])}</pre>" if message["text"] else "") + "</li>" for message in messages) + "</ul>"


def _read_outbox(path: Path) -> tuple[list[SentMessage], list[str]]:
    """Read the messages of parts 2 to 6 and name what is missing. A stopped run can leave an incomplete line."""
    if not path.is_file():
        return [], ["The outbox of parts 2 to 6. It shows the messages that these parts would send."]
    messages: list[SentMessage] = []
    missing: list[str] = []
    for line in path.read_bytes().splitlines():
        try:
            messages.append(cast(SentMessage, json.loads(line)))
        except ValueError:
            missing = ["A part of the outbox of parts 2 to 6. It shows the messages that these parts would send."]
    return messages, missing


def _outbox(report: ListReport, sent: Sequence[SentMessage], missing: Sequence[str]) -> str:
    messages = [message for operation in report["operations"] for message in operation["outbox"]]
    messages.extend(sent)
    warning = _text("The outbox of parts 2 to 6 is missing or incomplete, so the counts can be too low.",
                    "warn") if missing else ""
    counts = Counter(message["program"] for message in messages)
    total = sum(counts[program] for program in MESSAGES)
    folds = "".join(_fold(f"{html.escape(MESSAGES.get(program, f'Requests to {program}'))}: {count}",
                          _messages([message for message in messages if message["program"] == program]))
                    for program, count in counts.items())
    return _group("The outbox", _card(
        warning, _text(f"The copy sent nothing. Outside a copy, it would send {plural(total, 'message')}."), folds))


def _background(report: ListReport) -> str:
    alerts = report["background"]
    return _group("Old Review fault alerts", _card(
        _text("These alerts are old. They do not come from this run."),
        _fold(plural(len(alerts), "alert"), _messages(alerts)) if alerts else _text("There are no old alerts.")))


def _content(folder: Path, report: ListReport, full: FullRun, check: ChangeCheck = EMPTY_CHANGE_CHECK,
             lost: Sequence[str] = ()) -> str:
    problems = _problems(report, full) + _change_problems(check)
    sent, missing_outbox = _read_outbox(folder / full["outbox"])
    missing = [*lost, *_missing_files(folder, full), *missing_outbox, *_missing_results(report, full),
               *_missing_measurements(full)]
    first = "".join((_heading(report, full, problems, missing), _failures(problems, missing), _go(full), _stays(full),
                     _answer(full)))
    details = "".join((
        _stop_steps(full), _restore(full), _parts(report, full), _refusals(report), _changes(full), _lost_blocked(full),
        _watched(full), _change_states(check), _owner_moves(full), _operations(report), _pictures(folder, full),
        _outbox(report, sent, missing_outbox), _background(report), _run_facts(report, full),
    ))
    return f'<div class="first">{first}</div><h2>Details of the run</h2>{details}'


def write_page(folder: Path) -> Path:
    """Write report.html from the files in the folder. Show each missing result on the page."""
    lists, others, changes = folder / "report.json", folder / "full.json", folder / "changes.json"
    report = _load(lists, EMPTY_LIST_REPORT, lambda saved: _content(folder, saved, EMPTY_FULL_RUN))
    full = _load(others, EMPTY_FULL_RUN, lambda saved: _content(folder, EMPTY_LIST_REPORT, saved))
    check = _load(changes, EMPTY_CHANGE_CHECK, _checked_states)
    lost: list[str] = []
    if report is EMPTY_LIST_REPORT:
        lost.append(_lost_file(lists, "It has the results of part 1."))
    if full is EMPTY_FULL_RUN:
        lost.append(_lost_file(others, "It has the results of parts 2 to 6."))
    if check is EMPTY_CHANGE_CHECK:
        lost.append(_lost_file(changes, "It has the check of the state of each change.") if changes.is_file()
                    else "The check of the state of each change.")
    content = _content(folder, report, full, check, lost)
    page = folder / "report.html"
    write_text_atomic(page, '<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">'
                      + f'<meta name="viewport" content="width=device-width"><title>{html.escape(TITLE)}</title>'
                      + f"<style>{console_theme.CSS}{page_frame.STYLE}{STYLE}</style></head>"
                      + f"<body><main>{content}</main></body></html>\n")
    return page
