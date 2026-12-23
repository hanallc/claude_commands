"""Give cargo style the live proposals when the List holds them."""

from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from pathlib import Path
from typing import Final, TypedDict

from scripts.production import proposal_issue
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
    return _from_list(lambda: {
        str(issue.path): supplied(issue) for issue, _, _ in proposal_issue.proposal_sources(naming=(RULE_FIELD,))
        if issue.value(RULE_FIELD)})


def named_proposals(issues: Iterable[Path]) -> LiveProposals:
    """Read only the proposals at these ledger paths."""
    paths = tuple(issues)
    return _from_list(lambda: {str(path): supplied(proposal_issue.read_proposal(path)) for path in paths})
