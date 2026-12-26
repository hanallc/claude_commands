"""Give cargo style the live proposals when the List holds them.

natedev holds the List. The Mac can use one answer for several reads.
Usage: live_proposals.py all | named [<proposal>...] | records [<proposal>...] | store <folder> <owner or ""> |
       find <owner or ""> <decisions as JSON>
"""

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import errno
import json
import os
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from enum import Enum
from pathlib import Path
from typing import Final, NamedTuple, TypedDict, cast

from scripts.production import proposal_issue, staff
from scripts.production.issues import Issue
from scripts.production.proposal_issue import DecisionNotFiled

RULE_FIELD: Final = "style_rule"
FIELDS: Final = ("status", "tags", RULE_FIELD, "style_crate", "style_rule_blob", "production_id", "unit",
                 "style_answer", "date_created")


class SuppliedProposal(TypedDict):
    """The proposal values that cargo style reads."""

    fields: dict[str, list[str]]
    body: str


class ProposalFiles(Enum):
    """The proposal files are live, and cargo style reads them."""

    LIVE = "live"


LiveProposals = Mapping[str, SuppliedProposal] | ProposalFiles
ProposalFields = dict[str, list[str]]
KEY_PREFIX: Final = "proposal/"


def supplied(issue: Issue) -> SuppliedProposal:
    return {"fields": {name: issue.fields[name] for name in FIELDS if name in issue.fields}, "body": issue.value("body")}


def _from_list[Record](read: Callable[[], Mapping[str, Record]]) -> Mapping[str, Record] | ProposalFiles:
    while proposal_issue.moved():
        proposals = read()
        # A route change during the read makes these records a mixed state.
        if proposal_issue.moved():
            return proposals
    return ProposalFiles.LIVE


def live_proposals() -> LiveProposals:
    """Read each style proposal of the List by the path that the ledger keeps for it."""
    if not staff.is_owner():
        return _ask("all")
    return _from_list(lambda: {
        str(issue.path): supplied(issue) for issue, _, _ in proposal_issue.proposal_sources(naming=(RULE_FIELD,))
        if issue.value(RULE_FIELD)})


def named_proposals(issues: Iterable[Path]) -> LiveProposals:
    """Read only the proposals at these ledger paths. Without a path, tell only if the List holds the proposals."""
    paths = tuple(issues)
    if not staff.is_owner():
        return _ask("named", *map(staff.owner_path, paths))
    return _from_list(lambda: {str(path): supplied(proposal_issue.read_proposal(path)) for path in paths})


class ProposalReader:
    """Read proposals by the paths that the ledger keeps. The Mac asks once for each nonempty group of paths."""

    def __init__(self, issues: Iterable[Path]) -> None:
        self._fields: Mapping[str, ProposalFields] | ProposalFiles = ProposalFiles.LIVE
        if not staff.is_owner():
            paths = sorted({staff.owner_path(path) for path in issues})
            self._fields = cast(Mapping[str, ProposalFields] | ProposalFiles, _answer("records", *paths)) if paths else {}

    def exists(self, path: Path) -> bool:
        return path.is_file() if isinstance(self._fields, ProposalFiles) else staff.owner_path(path) in self._fields

    def read(self, path: Path) -> Issue:
        if isinstance(self._fields, ProposalFiles):
            return proposal_issue.read_proposal(path)
        if (fields := self._fields.get(staff.owner_path(path))) is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        return Issue(path, _local_fields(fields))


class SavedApprovals:
    """The approvals that natedev gave to the Mac. They stay the same until the Mac asks again."""

    def __init__(self, ask: Callable[[], Callable[[Path], bool]]) -> None:
        self._ask: Callable[[], Callable[[Path], bool]] = ask
        self._approved: Callable[[Path], bool] = ask()

    def __call__(self, issue: Path) -> bool:
        return self._approved(issue)

    def ask_again(self) -> None:
        self._approved = self._ask()


def read_proposal(path: Path) -> Issue:
    return ProposalReader((path,)).read(path)


def proposal_store_issues(folder: Path, *, owner: staff.StaffId | None = None) -> Iterator[Issue]:
    """Read the proposals of this store without their text."""
    if not staff.is_owner():
        answer = cast(Mapping[str, ProposalFields] | ProposalFiles, _answer("store", staff.owner_path(folder), owner or ""))
        if not isinstance(answer, ProposalFiles):
            return (Issue(Path(path).expanduser(), _local_fields(fields)) for path, fields in answer.items())
    return proposal_issue.proposal_store_issues(folder, owner=owner)


class DecisionQuery(NamedTuple):
    """The file name and the key of a decision."""

    path: str
    rule: str
    crate: str
    rule_blob: str


def decision_files(queries: Iterable[DecisionQuery], *, owner: staff.StaffId | None) -> tuple[Path | DecisionNotFiled, ...]:
    """Find each decision by its key. The Mac asks natedev one time for all of them."""
    queries = tuple(queries)
    if queries and not staff.is_owner():
        asked = json.dumps([query._replace(path=staff.owner_path(Path(query.path))) for query in queries])
        answer = cast(Mapping[str, str | None] | ProposalFiles, _answer("find", owner or "", asked))
        if not isinstance(answer, ProposalFiles):
            return tuple(DecisionNotFiled(Path(query.path)) if (saved := answer[str(index)]) is None else Path(saved).expanduser()
                         for index, query in enumerate(queries))
    return tuple(proposal_issue.decision_file(Path(query.path), rule=query.rule, crate=query.crate,
                                              rule_blob=query.rule_blob, owner=owner) for query in queries)


def require_generated_body(decision: Issue) -> None:
    """Refuse a decision that a refresh cannot write."""
    if not staff.is_owner() and "body" in decision.fields:
        _ = proposal_issue.generated_span(decision.value("body"), decision.path)
    else:
        proposal_issue.require_generated_body(decision.path)


def _placed_key(fields: ProposalFields, place: Callable[[Path], str]) -> ProposalFields:
    """A key can name a file. Write that path so that the other machine finds its own copy."""
    path = next(iter(fields.get("record_key", [])), "").removeprefix(KEY_PREFIX)
    return {**fields, "record_key": [KEY_PREFIX + place(Path(path))]} if path.startswith(("/", "~/")) else fields


def _sent_fields(issue: Issue) -> ProposalFields:
    return _placed_key(issue.fields, staff.owner_path)


def _local_fields(fields: ProposalFields) -> ProposalFields:
    return _placed_key(fields, lambda path: str(path.expanduser()))


def _found_paths(owner: staff.StaffId | None, asked: str) -> dict[str, str | None]:
    queries = [DecisionQuery(*query) for query in cast(list[list[str]], json.loads(asked))]
    found = decision_files((query._replace(path=str(Path(query.path).expanduser())) for query in queries), owner=owner)
    return {str(index): staff.owner_path(saved) if isinstance(saved, Path) else None for index, saved in enumerate(found)}


def _answer(*arguments: str) -> object:
    """Return the JSON answer of natedev, or LIVE when the proposal files are live."""
    done = staff.owner_read(__file__, list(arguments))
    if done.returncode:
        raise OSError(f"{staff.OWNER_MACHINE}: {' '.join(done.stderr.split()) or f'exit code {done.returncode}'}")
    answer = cast(object, json.loads(done.stdout))
    return ProposalFiles.LIVE if answer is None else answer


def _ask(*arguments: str) -> LiveProposals:
    answer = cast(LiveProposals, _answer(*arguments))
    if isinstance(answer, ProposalFiles):
        return answer
    # The ledger of the Mac keeps the paths of its own home folder.
    return {str(Path(path).expanduser()): proposal for path, proposal in answer.items()}


def main(argv: list[str]) -> int:
    """Answer the Mac on natedev. The answer is null when the proposal files are live."""
    answer: Mapping[str, object] | ProposalFiles
    match argv:
        case ["all"]:
            answer = _sent(live_proposals())
        case ["named", *paths]:
            answer = _sent(named_proposals(_local_paths(paths)))
        case ["records", *paths]:
            reader = ProposalReader(())
            answer = _from_list(lambda: {staff.owner_path(path): _sent_fields(reader.read(path))
                                         for path in _local_paths(paths) if reader.exists(path)})
        case ["store", folder, owner]:
            answer = _from_list(lambda: {
                staff.owner_path(issue.path): {name: values for name, values in _sent_fields(issue).items() if name != "body"}
                for issue in proposal_store_issues(Path(folder).expanduser(), owner=staff.StaffId(owner) if owner else None)})
        case ["find", owner, asked]:
            answer = _from_list(lambda: _found_paths(staff.StaffId(owner) if owner else None, asked))
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    print(json.dumps(None if isinstance(answer, ProposalFiles) else answer))
    return 0


def _local_paths(paths: Iterable[str]) -> tuple[Path, ...]:
    return tuple(Path(path).expanduser() for path in paths)


def _sent(proposals: LiveProposals) -> LiveProposals:
    return proposals if isinstance(proposals, ProposalFiles) else {
        staff.owner_path(Path(path)): proposal for path, proposal in proposals.items()}


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
