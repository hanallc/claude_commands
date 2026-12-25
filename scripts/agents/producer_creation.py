"""Keep the shared marker for a local producer creation record, and admit producer clones."""
from __future__ import annotations

import json
import re
import shlex
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import cast
from urllib.parse import quote

from scripts.agents import pane_record, remote
from scripts.lib import atomic_file, build_folders, models_registry, registry_rows
from scripts.lib import names as display_names
from scripts.production import staff

SECTION = "producer_creations"


def cast_path(name: str) -> Path:
    return pane_record.record_directory() / f".producer-cast-{quote(name, safe='')}"


def unit_cast_path(parent: str, name: str) -> Path:
    return pane_record.record_directory() / f".unit-cast-{quote(parent, safe='')}+{quote(name, safe='')}"


def record_path(name: str) -> Path:
    return pane_record.record_directory() / f".producer-add-{quote(name, safe='')}"


def clone_path(name: str) -> Path:
    return pane_record.record_directory() / f".clone-{quote(name.casefold(), safe='')}"


def read_record(path: Path) -> dict[str, object]:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{path}: invalid producer creation record")
    return cast(dict[str, object], raw)


def write_record(path: Path, record: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(path, json.dumps(record, sort_keys=True) + "\n")


@contextmanager
def operation(name: str) -> Generator[None]:
    with staff.slot_operation("producer-lifecycle", name), staff.slot_operation("producer-first-" + name, name):
        yield


def recovery_command(*arguments: str) -> str:
    loaded = display_names.runtime_names()
    if isinstance(loaded, display_names.Names):
        return shlex.join([loaded.audience("agents"), *arguments])
    scripts = Path(__file__).resolve().parents[1]
    return shlex.join([str(scripts / "lib/py"), str(scripts / "agents/shutdown.py"), *arguments])


def retry(name: str) -> str:
    return recovery_command("add-producer", name)


def check_name(name: str) -> None:
    staff.validate_name("producer", name)
    if name in {".", ".."} or any(mark in name for mark in "#[]="):
        raise ValueError(f"{name!r}: invalid producer name")


@dataclass(frozen=True)
class Marker:
    machine: str
    creation_id: str

    def value(self) -> str:
        return f"{self.machine}:{self.creation_id}"

    @classmethod
    def parse(cls, value: str) -> Marker:
        machine, _, creation_id = value.partition(":")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", machine) or not re.fullmatch(r"[0-9a-f]{32}", creation_id):
            raise ValueError("invalid producer creation marker")
        return cls(machine, creation_id)


def marker_for(record: Mapping[str, object]) -> Marker:
    creation_id = record.get("creation_id")
    if not isinstance(creation_id, str):
        raise ValueError("the creation record has no creation ID")
    return Marker.parse(f"{remote.this_machine()}:{creation_id}")


def require_record(name: str, record: Mapping[str, object]) -> Marker | None:
    creation = staff.producer_creation_registry("read", name)
    if isinstance(creation, staff.ProducerCreationRegistryStatus):
        return None
    marker = Marker.parse(creation.marker)
    if marker.machine != remote.this_machine() or record.get("creation_id") != marker.creation_id:
        raise ValueError(f"the creation record is on {marker.machine}. Run {retry(creation.name)} there.")
    return marker


def claim(name: str, marker: Marker) -> None:
    _ = staff.producer_creation_registry("claim", name, marker.value())


def finish(name: str, marker: Marker) -> None:
    _ = staff.producer_creation_registry("finish", name, marker.value())


def owner_registry_action(action: str, name: str,
                          value: str) -> staff.RecordedProducerCreation | staff.ProducerCreationRegistryStatus:
    """Compare and edit the marker on the staff owner under one lock."""
    staff.validate_name("producer", name)
    if any(mark in name for mark in "#[]="):
        raise ValueError("invalid producer creation key")
    key = name.casefold()
    with staff.slot_operation("producer-marker-" + key, name):
        path = models_registry.registry_path()
        before = models_registry.registry_text(path)
        markers = models_registry.parse_registry(before).get(SECTION, {})
        marker_name = next((stored for stored in markers if stored.casefold() == key), name)
        current = markers.get(marker_name)
        if action == "read":
            return (staff.RecordedProducerCreation(marker_name, current) if current
                    else staff.ProducerCreationRegistryStatus.ABSENT)
        marker = Marker.parse(value)
        if current and current != value:
            owner = Marker.parse(current)
            raise ValueError(f"the creation record is on {owner.machine}. Run {retry(marker_name)} there.")
        if action == "claim":
            if current is not None:
                raise ValueError(f"{name}: the producer already has a creation marker")
            with suppress(staff.StaffAbsent):
                if any(row.name.casefold() == key for row in staff.authority_snapshot().all_rows):
                    raise ValueError(f"{name}: a staff row already has this name")
            edits = [registry_rows.RowChange(SECTION, name, f"{name}={marker.value()}")]
        elif action == "finish":
            edits = [registry_rows.RowChange(SECTION, marker_name, "")]
        else:
            raise ValueError("unknown producer creation action")
        after = registry_rows.replay(before, edits, False)
        _ = models_registry.store_registry(path, before, after, f"{action} producer creation for {name}")
        return staff.ProducerCreationRegistryStatus.UPDATED


def admit_clone(name: str, identity: str, clone_of: staff.ProducerClone, folder: staff.PresentWorktree,
                home: staff.SessionHome) -> staff.StaffRow:
    """Admit the producer clone when no creation of the name is pending."""
    staff.validate_name("session", name)
    check_name(name)
    if not home.path.is_absolute():
        raise staff.StaffRefused(f"{name}: the session home must be absolute")
    if not staff.is_owner():
        return staff.remote_producer_clone(name, identity, clone_of, folder, home)
    checkouts = (folder.path,) if staff.same_worktree_host(folder.machine, remote.local_machine()) else ()
    with (build_folders.hold_checkout_publication(*checkouts),
          staff.slot_operation("producer-marker-" + name.casefold(), name)):
        try:
            _ = require_record(name, {})
        except ValueError as error:
            raise staff.StaffRefused(str(error)) from error
        return staff.admit_producer_clone(name, identity, clone_of, folder, home)
