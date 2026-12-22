#!/usr/bin/env python3
"""The nightly review's open candidates, as one Markdown table in the order /next efficiency ranks them.

Usage: candidates.py                   print the table
       candidates.py next              print the one candidate /next efficiency shows, and pin it
       candidates.py record <report>   file each candidate on the List or in the ledger
       candidates.py outcome E<n> <state> [--applied '<repo> <sha>'] [--ledger <path>] [--waiting-why '<reason>']
                                       write the outcome on ledger line n: accepted (with
                                       --applied), declined, deferred, done or relayed

The moved route prints the List number and title. The source route writes one ledger line for each candidate.

Deferred outcomes require --waiting-why. The existing review file beside the ledger stores the reason.

    - <night> <scope>: <title> [gain/week: <gain>] — <state>
    - <night> <scope>, also found: <title> [gain/week: <gain>] — <state>

A line is open while it ends `— proposed` or `— deferred`. The gain is measured user-visible time
(`38 min waiting`, `2.5 h red CI`) or a share of tokens (`3.1% of tokens`); a line with no tag is
unmeasured. Time ranks before tokens and unmeasured comes last, as /next efficiency ranks them;
candidates that rank alike go oldest night first. The table and `next` follow urgency.py under the
queue name `efficiency`: the candidate `next` showed leads until its outcome is written, and one the
user moved to the end goes last.

The note at ~/rust/hanadocs/nightly improvement list.md shows the open candidates.
NIGHTLY_REVIEW_NOTE replaces that path; both commands rewrite the note.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import re
import socket
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import NamedTuple, cast

from scripts.list_stop.admission import admitted
from scripts.console_text import check as console_text
from scripts.notify import review

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import conf

from scripts.lib import urgency  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.production import list_records, list_settings, new_records, staff
from scripts.review_links import efficiency_reviews, review_events


# The List item side imports the Review reader, which imports this module.
DECISION_ITEMS = "scripts.review_links.decision_items"


def state_root() -> Path:
    settings = conf.read("nightly_review")
    override = os.environ.get("XDG_STATE_HOME")
    base = Path(override) if override else Path(settings.text("state_directory")).expanduser()
    return base / settings.text("state_folder")


LINE = re.compile(
    r"^- (?P<night>\d{4}-\d{2}-\d{2}(?:-[a-z]+)?) (?P<scope>[^:,]+)(?:, (?P<kind>also found|noted))?: (?P<body>.+)$"
)
OPEN_END = re.compile(r" — (?P<state>proposed|deferred)\s*$")
TAG = re.compile(r"\s*\[gain/week: (?P<gain>[^\]]+)\]\s*$")
BY = re.compile(r"\s*\[by: (?P<by>[^\]]+)\]\s*$")
GAIN = re.compile(r"^(?P<number>\d[\d,]*(?:\.\d+)?)\s*(?:(?P<minutes>min(?:utes?)?\b)|(?P<hours>h(?:ours?)?\b)|(?P<percent>%))")
REPORT_FIELD = re.compile(r"^\*\*(?P<name>[^*:]+):\*\*\s*(?P<value>.*)$")
# A night writes its Also found and Noted items as a bulleted or a numbered list.
ITEM_LINE = re.compile(r"^(?:- |\d+\. )(?P<text>.+)$")
ITEM_LEAD = re.compile(r"^\*\*(?P<title>.+?)\*\*")
ITEM_KINDS = {"Also found": "also found", "Noted": "noted"}
UNMEASURED_RANK = 2
# The name urgency.py pins the candidate /next showed under.
QUEUE = "efficiency"


class TimeGain(NamedTuple):
    """User-visible time a week: waiting, red CI, failed runs."""
    minutes: float


class TokenGain(NamedTuple):
    """A share of a week's tokens."""
    percent: float


class Unmeasured(NamedTuple):
    pass


Gain = TimeGain | TokenGain | Unmeasured


class Candidate(NamedTuple):
    night: str
    scope: str
    # "" for a night's proposal, else "also found" or "noted".
    kind: str
    title: str
    # The tag's words as written; empty when the line carries no tag.
    gain_text: str
    state: str
    # The source unit's fixed staff id; empty when the source is unknown.
    by: str = ""

    @property
    def area(self) -> str:
        return f"{self.scope}, {self.kind}" if self.kind else self.scope

    @property
    def head(self) -> str:
        """The start of this candidate's ledger line, which no other candidate shares."""
        return f"- {self.night} {self.area}: {self.title}"

    @property
    def annotations(self) -> str:
        tag = f" [gain/week: {self.gain_text}]" if self.gain_text else ""
        source = f" [by: {self.by}]" if self.by else ""
        return tag + source

    @property
    def line(self) -> str:
        return f"{self.head}{self.annotations} — {self.state}"


class ListCandidate(NamedTuple):
    path: Path
    key: str
    candidate: Candidate
    title: str

    @property
    def owner(self) -> staff.StaffId:
        return staff.StaffId(self.key.split("/")[1])


def moved() -> bool:
    return list_settings.is_moved(list_settings.Family.EFFICIENCY)


def list_candidates(identity: str = "") -> Iterator[ListCandidate]:
    """Read the candidate from its List report and the facts for that report."""
    if not moved():
        return
    rows = list_records.scan_list_records(only_items=frozenset((identity,))) if identity else list_records.scan_list_records()
    for row in rows:
        item = row.item
        report = item.report
        if (not isinstance(report, list_records.ListReport) or report.kind is not list_records.ReportKind.EFFICIENCY
                or report.evidence_key not in item.record_details):
            continue
        details = cast(new_records.EfficiencyDetails, item.record_details[report.evidence_key])
        state = "done" if item.state is list_records.ItemState.CLOSED else "proposed"
        kind = details["kind"]
        candidate = Candidate(details["night"], details["scope"], "" if kind == "proposal" else kind,
                              "", details["gain"], state, details["source_unit"])
        head = f"- {candidate.night[:10]} {report.words}"
        title = head.removeprefix(candidate.head).removesuffix(candidate.annotations)
        path = list_records.item_store(row.keeper).path(item.id)
        yield ListCandidate(path, report.evidence_key, candidate._replace(title=title), item.title)


def read_gain(text: str) -> Gain:
    found = GAIN.match(text.strip())
    if found is None:
        return Unmeasured()
    number = float(found["number"].replace(",", ""))
    if found["percent"]:
        return TokenGain(number)
    return TimeGain(number * 60 if found["hours"] else number)


def rank(candidate: Candidate) -> tuple[int, float]:
    """Sort key: user-visible time first, then share of tokens, each largest first; unmeasured last."""
    match read_gain(candidate.gain_text):
        case TimeGain(minutes):
            return (0, -minutes)
        case TokenGain(percent):
            return (1, -percent)
        case Unmeasured():
            return (UNMEASURED_RANK, 0.0)


def open_candidate(line: str) -> Candidate | None:
    """The candidate a ledger line holds while it is open, else None."""
    found = LINE.match(line)
    ending = OPEN_END.search(line)
    if found is None or ending is None:
        return None
    title = OPEN_END.sub("", found["body"])
    source = BY.search(title)
    by = source["by"].strip() if source else ""
    if source is not None:
        title = title[: source.start()]
    tag = TAG.search(title)
    gain_text = tag["gain"].strip() if tag else ""
    if tag is not None:
        title = title[: tag.start()]
    return Candidate(found["night"], found["scope"].strip(), found["kind"] or "", title.strip(), gain_text, ending["state"], by)


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []


def ranked(lines: list[str]) -> list[Candidate]:
    """Every open candidate, best first; candidates that rank alike go oldest night first, then in ledger order."""
    found = [candidate for line in lines if (candidate := open_candidate(line)) is not None]
    return sorted(found, key=lambda candidate: (rank(candidate), candidate.night[:10]))


def night_day(candidate: Candidate) -> datetime | None:
    try:
        return datetime.fromisoformat(candidate.night[:10])
    except ValueError:
        return None


def candidate_entry(candidate: Candidate) -> urgency.Entry[Candidate]:
    return urgency.Entry(candidate.head, candidate, since=night_day(candidate), value=tuple(-part for part in rank(candidate)))


def entries(lines: list[str]) -> list[urgency.Entry[Candidate]]:
    """Order open ledger and List candidates together."""
    found = ranked(lines)
    found.extend(saved.candidate for saved in list_candidates() if saved.candidate.state != "done")
    return [candidate_entry(each) for each in found]


def ordered(lines: list[str]) -> list[Candidate]:
    """Every open candidate in the order the table and /next show: the pinned one first, moved ones last."""
    return [entry.item for entry in urgency.queue_order(entries(lines), QUEUE)]


def escaped(cell: str, width: int) -> str:
    text = " ".join(cell.split()).replace("|", "\\|")
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def table(candidates: list[Candidate]) -> str:
    width = conf.read("nightly_review").whole("title_characters")
    lines = ["| Pick | Night | Area | Candidate | Gain per week | State |", "| --- | --- | --- | --- | --- | --- |"]
    for index, candidate in enumerate(candidates):
        # With nothing measured there is no basis for a pick, so no row is marked.
        pick = "recommended" if index == 0 and rank(candidate)[0] < UNMEASURED_RANK else ""
        cells = (pick, candidate.night, candidate.area, candidate.title, candidate.gain_text, candidate.state)
        lines.append("| " + " | ".join(escaped(cell, width) for cell in cells) + " |")
    return "\n".join(lines)


def now() -> datetime:
    return datetime.now(user_zone())


def write_note(body: str) -> None:
    value = os.environ.get("NIGHTLY_REVIEW_NOTE")
    note = Path(value).expanduser() if value else Path(conf.read("nightly_review").text("note_path")).expanduser()
    try:
        on_list = moved()
        if not note.parent.is_dir() or not (on_list or (state_root() / "ledger.md").is_file()):
            return
        moment = now().astimezone(user_zone())
        host = socket.gethostname().split(".", 1)[0]
        origin = "the List and the ledger" if on_list else "the nightly review's ledger"
        read_line = (
            f"Read {moment:%Y-%m-%d %H:%M} {moment:%Z} from {origin} on {host}. "
            "The nightly review rewrites this note; edits made here are lost."
        )
        write_text_atomic(note, f"{read_line}\n\n{body}\n")
        note.chmod(0o644)
    except OSError as error:
        print(f"candidates: cannot write {note}: {error}", file=sys.stderr)


def gain_words(value: str) -> str:
    """A report's gain as a tag's words; empty when the report calls it unmeasured or leaves it out."""
    text = value.strip().rstrip(".")
    return "" if not text or text.lower().startswith("unmeasured") else text


def item_candidate(night: str, scope: str, kind: str, text: str) -> Candidate:
    """One Also found or Noted item: its bold lead is the title, and a closing tag is its gain."""
    tag = TAG.search(text)
    body = text[: tag.start()] if tag else text
    lead = ITEM_LEAD.match(body)
    title = lead["title"] if lead else re.split(r"[.:] ", body, maxsplit=1)[0]
    return Candidate(night, scope, kind, title.strip().rstrip(".:"), gain_words(tag["gain"]) if tag else "", "proposed")


def report_candidates(night: str, lines: list[str]) -> list[Candidate]:
    """A report's proposal, then its Also found and Noted items. Empty when it names no title or target."""
    title = next((line[2:].strip() for line in lines if line.startswith("# ")), "")
    fields: dict[str, str] = {}
    items: list[tuple[str, str]] = []
    section = ""
    for line in lines:
        field = REPORT_FIELD.match(line)
        item = ITEM_LINE.match(line)
        if field is not None:
            section = field["name"].strip()
            _ = fields.setdefault(section, field["value"])
        elif item is not None and section in ITEM_KINDS:
            items.append((ITEM_KINDS[section], item["text"].strip()))
        elif line.strip() and not line[0].isspace():
            # A paragraph closes the item list, so a list below it (what was denied tonight) is no candidate.
            section = ""
    scope = fields.get("Target", "").strip()
    if not title or not scope:
        return []
    proposal = Candidate(night, scope, "", title, gain_words(fields.get("Gain per week", "")), "proposed")
    return [proposal, *(item_candidate(night, scope, kind, text) for kind, text in items)]


def _recorded_index(candidate: Candidate, lines: list[str]) -> int | None:
    complete = re.compile(re.escape(candidate.head)
                          + r"(?: \[gain/week: [^\]]+\])?(?: \[by: [^\]]+\])? — "
                          + r"(?:proposed|deferred|accepted|declined|done|relayed)(?:[ ,].*)?")
    return next((index for index, line in enumerate(lines) if complete.fullmatch(line)), None)


def record(report: Path) -> int:
    lines = read_lines(report)
    entries_to_save = report_candidates(report.parent.name, lines)
    if not entries_to_save:
        print(f"candidates: {report} has no `# <title>` and `**Target:**` to record", file=sys.stderr)
        return 1
    identity = staff.caller_identity()
    members = staff.snapshot()
    caller = members.by_current_session(identity) if identity else None
    by = caller.id if caller is not None and caller.kind == "unit" else ""
    ledger = state_root() / "ledger.md"
    try:
        known = read_lines(ledger)
        recorded = {saved.candidate.head for saved in list_candidates()}
        reviewed: list[tuple[Candidate, review.QuestionKey]] = []
        reasons: list[str] = []
        for index, candidate in enumerate(entries_to_save):
            if candidate.head in recorded or _recorded_index(candidate, known) is not None:
                continue
            console_text.require((candidate.title, candidate.scope, candidate.gain_text),
                                 "efficiency candidate")
            key = console_text.draft_key("nightly-candidate", str(ledger.resolve()), str(report.resolve()), str(index))
            draft = f"{candidate.scope}\n\n{candidate.gain_text}".strip()
            outcome = console_text.check(draft, "efficiency candidate", key=key, title=candidate.title)
            if reason := console_text.refusal_reason(outcome, "efficiency candidate"):
                reasons.append(f"{candidate.title}: {reason}")
            else:
                reviewed.append((candidate._replace(by=by), key))
        if reasons:
            raise ValueError("\n".join(reasons))
        with efficiency_reviews.ledger_lock(ledger):
            known = read_lines(ledger)
            decision_items = import_module(DECISION_ITEMS)
            new: list[str] = []
            if moved():
                file_new = cast(Callable[[Path, Path, list[Candidate], staff.StaffSnapshot], list[str]],
                                decision_items.file_new_efficiencies)
                pending = [candidate for candidate, _ in reviewed if _recorded_index(candidate, known) is None]
                new = file_new(ledger, report, pending, members) if pending else []
            else:
                for candidate, _ in reviewed:
                    if _recorded_index(candidate, known) is not None:
                        continue
                    # Keep the positions of the previously saved ledger lines.
                    incomplete = next((index for index, line in enumerate(known)
                                       if line and candidate.line.startswith(line)), None)
                    if incomplete is None:
                        known.append(candidate.line)
                    else:
                        known[incomplete] = candidate.line
                    new.append(candidate.line)
                if new:
                    print("\n".join(new), flush=True)
                    write_text_atomic(ledger, "\n".join(known) + "\n")
            indexes = [index for candidate in entries_to_save if
                       (index := _recorded_index(candidate, known)) is not None]
            file_rows = cast(Callable[[Path, list[int], list[str], staff.StaffSnapshot], None],
                             decision_items.file_efficiencies)
            if indexes:
                file_rows(ledger, indexes, known, members)
            if not new:
                print("nothing new to record")
            for _, key in reviewed:
                console_text.clear_refusal(key)
            open_candidates = ordered(known)
            write_note(table(open_candidates) if open_candidates else "no open candidates")
    except (ValueError, OSError) as error:
        print(f"candidates: {error}", file=sys.stderr)
        return 1
    return 0


OUTCOMES = ("accepted", "declined", "deferred", "done", "relayed")
EFFICIENCY_ID = re.compile(r"^(?:.*/)?E(?P<number>[1-9]\d*)$")


def outcome_words(state: str, applied: str, today: str) -> str:
    """The ledger ending that /next efficiency names for each outcome."""
    return {"accepted": f"accepted {today}, applied ({applied})", "done": f"done {today}",
            "relayed": f"relayed {today}"}.get(state, state)


class OutcomeRefused(ValueError):
    """The ledger line is not an open candidate."""


def record_outcome(identity: str, state: str, applied: str, ledger: Path, *, waiting_why: str = "") -> tuple[bool, str]:
    """Save the outcome and close its List item when the outcome is final."""
    def save() -> tuple[bool, str]:
        return record_ledger_outcome(identity, state, applied, ledger, waiting_why=waiting_why)

    if state == "deferred":
        return save()
    found = EFFICIENCY_ID.match(identity)
    if found is None:
        raise OutcomeRefused(f"{identity}: this change of a List efficiency is not available.")
    close_line = cast(Callable[[Path, int, Callable[[], tuple[bool, str]]], tuple[bool, str]],
                      import_module(DECISION_ITEMS).close_ledger_line)
    return close_line(ledger, int(found["number"]) - 1, save)


def record_ledger_outcome(identity: str, state: str, applied: str, ledger: Path, *,
                          waiting_why: str = "") -> tuple[bool, str]:
    """Save the ledger outcome and return whether the line changed, and the line."""
    reason = review_events.require_waiting_why(waiting_why) if state == "deferred" else ""
    found = EFFICIENCY_ID.match(identity)
    if found is None:
        raise OutcomeRefused(f"{identity}: this change of a List efficiency is not available.")
    key = console_text.draft_key("nightly-deferral", str(ledger.resolve()), found["number"])
    with efficiency_reviews.ledger_lock(ledger):
        lines = read_lines(ledger)
        index = int(found["number"]) - 1
        line = lines[index] if index < len(lines) else ""
        words = outcome_words(state, applied, now().astimezone(user_zone()).strftime("%Y-%m-%d"))
        unchanged = line.endswith(" — " + words)
        if not unchanged and open_candidate(line) is None:
            if not line:
                raise OutcomeRefused(f"No candidate at that position in {ledger}")
            raise OutcomeRefused(f"This candidate is no longer open: {line}")
        if reason:
            console_text.require(reason, "efficiency candidate", identity=key, refusal=OutcomeRefused)
            _ = efficiency_reviews.record(ledger, f"E{found['number']}", "Deferred: " + reason, review_events.KeepMark(),
                                          who="filer", waiting_why=reason)
            console_text.clear_refusal(key)
        if unchanged:
            return False, line
        lines[index] = OPEN_END.sub(" — " + words, lines[index])
        write_text_atomic(ledger, "\n".join(lines) + "\n")
        try:
            if ledger == state_root() / "ledger.md":
                open_candidates = ordered(lines)
                write_note(table(open_candidates) if open_candidates else "no open candidates")
        except (OSError, conf.Unusable) as error:
            print(f"candidates: outcome saved in {ledger}; cannot update the nightly summary: {error}", file=sys.stderr)
        return True, lines[index]


def outcome(identity: str, state: str, applied: str, ledger: Path, *, waiting_why: str = "") -> int:
    found = EFFICIENCY_ID.match(identity)
    if (found is None and not re.fullmatch(r"(?:.*/)?L[1-9][0-9]*", identity)
            or state not in OUTCOMES or (state == "accepted") != bool(applied)):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        changed, line = record_outcome(identity, state, applied, ledger, waiting_why=waiting_why)
    except (ValueError, OSError) as error:
        print(f"candidates: {error}", file=sys.stderr)
        return 1
    print(line if changed else f"unchanged: {line}")
    return 0


USAGE = ("usage: candidates.py [next | record <report> | outcome <E<n>> "
         "(accepted --applied '<repo> <sha>' | declined | deferred --waiting-why '<reason>' | done | relayed) [--ledger <path>]]")


@admitted
def main(arguments: list[str]) -> int:
    match arguments:
        case ["outcome", identity, state, *options]:
            settings = dict(zip(options[::2], options[1::2]))
            if len(options) % 2 or set(settings) - {"--applied", "--ledger", "--waiting-why"}:
                print(USAGE, file=sys.stderr)
                return 2
            ledger = Path(settings["--ledger"]).expanduser() if "--ledger" in settings else state_root() / "ledger.md"
            return outcome(identity, state, settings.get("--applied", ""), ledger,
                           waiting_why=settings.get("--waiting-why", ""))
        case []:
            candidates = ordered(read_lines(state_root() / "ledger.md"))
            body = table(candidates) if candidates else "no open candidates"
            print(body)
            write_note(body)
            return 0
        case ["next"]:
            # One candidate only: the user asks for the next one when they want it (user, 2026-10-20).
            shown = urgency.top(entries(read_lines(state_root() / "ledger.md")), QUEUE)
            print(shown.item.line if shown is not None else "no open candidates")
            return 0
        case ["record", report]:
            return record(Path(report).expanduser())
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
