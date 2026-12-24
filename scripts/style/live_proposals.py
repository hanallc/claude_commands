"""Give cargo style the live proposals when the List holds them.

natedev holds the List. The Mac asks natedev for each read.
Usage: live_proposals.py all | named [<proposal>...]
"""

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys
from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from pathlib import Path
from typing import Final, TypedDict, cast

from scripts.production import proposal_issue, staff
from scripts.production.issues import Issue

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


def supplied(issue: Issue) -> SuppliedProposal:
    return {"fields": {name: issue.fields[name] for name in FIELDS if name in issue.fields}, "body": issue.value("body")}


def _from_list(read: Callable[[], Mapping[str, SuppliedProposal]]) -> LiveProposals:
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
        return _ask("named", *map(staff.natedev_path, paths))
    return _from_list(lambda: {str(path): supplied(proposal_issue.read_proposal(path)) for path in paths})


def _ask(*arguments: str) -> LiveProposals:
    done = staff.natedev_read(__file__, list(arguments))
    if done.returncode:
        raise OSError(f"natedev: {' '.join(done.stderr.split()) or f'exit code {done.returncode}'}")
    answer = cast(dict[str, SuppliedProposal] | None, json.loads(done.stdout))
    if answer is None:
        return ProposalFiles.LIVE
    # The ledger of the Mac keeps the paths of its own home folder.
    return {str(Path(path).expanduser()): proposal for path, proposal in answer.items()}


def main(argv: list[str]) -> int:
    """Answer the Mac on natedev. The answer is null when the proposal files are live."""
    match argv:
        case ["all"]:
            proposals = live_proposals()
        case ["named", *paths]:
            proposals = named_proposals(Path(path).expanduser() for path in paths)
        case _:
            print("usage: live_proposals.py all | named [<proposal>...]", file=sys.stderr)
            return 2
    print(json.dumps(None if isinstance(proposals, ProposalFiles) else
                     {staff.natedev_path(Path(path)): proposal for path, proposal in proposals.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
