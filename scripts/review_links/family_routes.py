"""Find the record family of an old key and the route of that family in the List."""
from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from pathlib import Path
import re
from threading import Lock
from typing import cast

from scripts.production import list_settings
from scripts.review_links import review_keys


FAMILY_PREFIXES = {
    "question": list_settings.Family.QUESTIONS,
    "investigation": list_settings.Family.INVESTIGATIONS,
    "proposal": list_settings.Family.PROPOSALS,
    "efficiency": list_settings.Family.EFFICIENCY,
}


type PlannedChanges = dict[str, tuple[str, str]]
_plans: dict[tuple[Path, tuple[int, int, int]], PlannedChanges] = {}
_plan_lock = Lock()


def _change_items(path: Path, revision: tuple[int, int, int]) -> dict[str, tuple[str, str]]:
    # family_move imports review_page, which imports this module.
    planned_items = cast(Callable[[list_settings.Family], PlannedChanges],
                         import_module("scripts.production.family_move").planned_items)
    with _plan_lock:
        if (path, revision) not in _plans:
            planned = planned_items(list_settings.Family.CHANGES)
            _plans.clear()
            _plans[path, revision] = planned
        return _plans[path, revision]


def change_items() -> dict[str, tuple[str, str]]:
    """Index each old key by its planned keeper and item, including stored rows."""
    plan_path = cast(Callable[[list_settings.Family], Path], import_module("scripts.production.family_move").plan_path)
    path = plan_path(list_settings.Family.CHANGES)
    try:
        info = path.stat()
    except FileNotFoundError:
        if list_settings.is_moved(list_settings.Family.CHANGES):
            raise
        return {}
    return _change_items(path, (info.st_size, info.st_ctime_ns, info.st_ino))


def family_of(key: str) -> list_settings.Family | None:
    """Give the family of a record key. An action and an unknown key have no family."""
    if review_keys.split_row_key(key):
        return list_settings.Family.CHANGES
    if re.fullmatch(r"hana/(?:A[1-9]|D[1-4])", key):
        try:
            if key in change_items():
                return list_settings.Family.CHANGES
        except FileNotFoundError:
            # Let the moved form handler keep the send until the plan returns.
            return list_settings.Family.CHANGES
    prefix, _, record = key.partition("/")
    return FAMILY_PREFIXES.get(prefix) if record else None


def is_moved(key: str) -> bool:
    """Tell if the List items hold the records of this family. Read the setting again for each request."""
    family = family_of(key)
    return family is not None and list_settings.is_moved(family)
