"""Read Studio approvals for public names during a Hana promotion."""

from collections.abc import Collection
import json
import re
import sys
from typing import cast

from scripts.production import change_routing, list_records
from scripts.review_links import go_ledger, public_yes

_WHAT_ITEM = re.compile(r"`([^`]+)`")


def _approved_names(accepted_names: Collection[Collection[str]]) -> set[str]:
    root = change_routing.review_root()
    wanted = {name for names in accepted_names for name in names}
    approved: set[str] = set()
    for path in (root / go_ledger.LEDGER_FOLDER).glob("*.json"):
        try:
            entry = go_ledger.read(root, path.stem)
        except (OSError, ValueError):
            continue
        matches = wanted.intersection(_WHAT_ITEM.findall(entry["what"])) - approved
        if not matches or entry.get("origin") != "Studio" or entry["go_id"] != path.stem:
            continue
        found = go_ledger.closed_ask(entry)
        if found is None:
            continue
        _, item, ask = found
        if (ask.kind is list_records.AskKind.APPROVAL and isinstance(ask.status, list_records.AskGiven)
                and any(isinstance(change.what, list_records.GoGiven) and change.what.ask == ask and change.source == "nate"
                        for change in item.log)):
            approved.update(matches)
            if all(not approved.isdisjoint(names) for names in accepted_names):
                break
    return approved | public_yes.approved_names(wanted - approved)


if __name__ == "__main__":
    requested = cast(list[list[str]], json.load(sys.stdin))
    print(json.dumps(sorted(_approved_names(requested))))
