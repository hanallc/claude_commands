"""Read and write the model, family routes and owner queues in a List folder."""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, cast

from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import list_records, record_store, staff


MODEL_FILE = ".model.json"
ROUTES_FILE = ".routes.json"
SOURCES_FOLDER = ".sources"
SETTINGS_PATHS = frozenset((MODEL_FILE, ROUTES_FILE, SOURCES_FOLDER))


class Model(StrEnum):
    OLD = "old"
    NEW = "new"


class Family(StrEnum):
    QUESTIONS = "questions"
    INVESTIGATIONS = "investigations"
    PROPOSALS = "proposals"
    EFFICIENCY = "efficiency"
    CHANGES = "changes"


class Route(StrEnum):
    SOURCE = "source"
    MOVED = "moved"


class Source(StrEnum):
    OLD = "old"
    LIST = "List"


@dataclass(frozen=True)
class QueueRow:
    row: str
    words: str
    item: int | Literal["not moved"]
    made: bool
    pending: bool
    extra_keys: tuple[tuple[str, object], ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        list_records.validate_one_line(self.row, "queue row")
        if self.item != "not moved" and (type(self.item) is not int or self.item < 1):
            raise list_records.ListError("invalid queue item number")


@dataclass(frozen=True)
class OwnerSource:
    source: Source
    queue_map: tuple[QueueRow, ...] = ()


def row_open(row: QueueRow, log: Iterable[list_records.ItemChange]) -> bool:
    return row.item != "not moved" and not any(
        isinstance(entry.what, list_records.QueueDone) and entry.what.row == row.row for entry in log)


def _read(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return list_records.json_fields(cast(object, json.loads(text)))


def _write(path: Path, fields: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(fields, ensure_ascii=False) + "\n", new_file_mode=0o600)


def read_model(folder: Path) -> Model:
    return Model(_read(folder / MODEL_FILE).get("model", Model.OLD))


def now() -> datetime:
    return datetime.now(UTC)


def read_since(folder: Path) -> list_records.Timestamp:
    fields = _read(folder / MODEL_FILE)
    since = fields.get("since")
    if fields.get("model") == Model.NEW and isinstance(since, str):
        return list_records.time_value(since)
    return list_records.NoTimestamp.UNSET


def write_model(folder: Path, model: Model) -> None:
    path = folder / MODEL_FILE
    fields = _read(path)
    if model is Model.NEW and fields.get("model") != Model.NEW:
        fields["since"] = now().isoformat()
    elif model is Model.OLD:
        _ = fields.pop("since", None)
    _write(path, {**fields, "model": Model(model)})


def read_routes(folder: Path) -> dict[Family, Route]:
    fields = _read(folder / ROUTES_FILE)
    return {family: Route(fields.get(family, Route.SOURCE)) for family in Family}


def active_keeper() -> staff.StaffRow | None:
    """Find the List whose routes Studio reads."""
    return record_store.list_keeper(conf.read("console"), staff.snapshot())


def is_moved(family: Family, *, sources: list[Path] | None = None, writing: bool = False) -> bool:
    """Tell if the List items hold the records of this family. Read the setting again for each call."""
    try:
        keeper = staff.list_keeper_id()
    except staff.ListKeeperUnset as error:
        if writing:
            raise conf.Unusable(str(error)) from error
        return False
    folder = list_records.folder(keeper)
    if sources is not None:
        sources.append(folder / ROUTES_FILE)
    return read_routes(folder)[family] is Route.MOVED


def write_routes(folder: Path, routes: Mapping[Family, Route]) -> None:
    path = folder / ROUTES_FILE
    fields = _read(path)
    for family, route in routes.items():
        fields[Family(family)] = Route(route)
    _write(path, fields)


def _source_path(folder: Path, owner: staff.StaffId) -> Path:
    return folder / SOURCES_FOLDER / (list_records.staff_id(owner, "owner") + ".json")


def _rows(fields: dict[str, object]) -> list[dict[str, object]]:
    raw = fields.get("queue_map", [])
    if not isinstance(raw, list):
        raise list_records.ListError("queue_map must be a list")
    return [list_records.json_fields(row) for row in cast(list[object], raw)]


def _row(fields: dict[str, object]) -> QueueRow:
    match fields:
        case {"row": str(row), "words": str(words), "item": item, "made": bool(made), "pending": bool(pending), **extra} if (
                type(item) is int or item == "not moved"):
            return QueueRow(row, words, item if type(item) is int else "not moved", made, pending,
                            extra_keys=tuple(extra.items()))
        case _:
            raise list_records.ListError("invalid queue row")


def read_source(folder: Path, owner: staff.StaffId) -> OwnerSource:
    fields = _read(_source_path(folder, owner))
    return OwnerSource(Source(fields.get("source", Source.OLD)), tuple(map(_row, _rows(fields))))


def write_source(folder: Path, owner: staff.StaffId, setting: OwnerSource) -> None:
    path = _source_path(folder, owner)
    fields = _read(path)
    prior = {_row(raw).row: raw for raw in _rows(fields)}
    fields["source"] = Source(setting.source)
    fields["queue_map"] = [
        {**prior.get(row.row, {}), **dict(row.extra_keys), "row": row.row, "words": row.words, "item": row.item,
         "made": row.made, "pending": row.pending} for row in setting.queue_map
    ]
    _write(path, fields)
