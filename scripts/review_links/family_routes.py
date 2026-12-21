"""Find the record family of an old key and the route of that family in the List."""
from __future__ import annotations

import re

from scripts.lib import conf
from scripts.production import list_records, list_settings, record_store, staff


CHANGE_KEY = re.compile(r"[^/]+/C\d+")
FAMILY_PREFIXES = {
    "question": list_settings.Family.QUESTIONS,
    "investigation": list_settings.Family.INVESTIGATIONS,
    "proposal": list_settings.Family.PROPOSALS,
    "efficiency": list_settings.Family.EFFICIENCY,
}


def family_of(key: str) -> list_settings.Family | None:
    """Give the family of a record key. An action and an unknown key have no family."""
    if family := FAMILY_PREFIXES.get(key.partition("/")[0]):
        return family
    return list_settings.Family.CHANGES if CHANGE_KEY.fullmatch(key) else None


def is_moved(key: str) -> bool:
    """Tell if the List items hold the records of this family. Read the setting again for each request."""
    family = family_of(key)
    if family is None:
        return False
    keeper = record_store.list_keeper(conf.read("console"), staff.snapshot())
    if keeper is None:
        return False
    return list_settings.read_routes(list_records.folder(keeper.id))[family] is list_settings.Route.MOVED
