"""Read registrations and lease holders for remote copies."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, cast

from scripts.lib import conf, file_lock, process_start
from scripts.lib.boot_identity import boot_identity
from scripts.lib.copy_record import ALL_REPOSITORIES, AllRepositories, CopyError, RepositoryScope, SelectedRepository

if TYPE_CHECKING:
    from scripts.mac_test import floor_claims
    from scripts.production import staff


@dataclass(frozen=True)
class CopiesConfiguration:
    remote_registry: Path
    git_timeout_seconds: float
    guard_timeout_seconds: float
    allow_list: dict[str, str]


def config_settings() -> tuple[Path, dict[str, str]]:
    source = "copies" if os.environ.get("CONF_DIR") else conf.repository_root() / "config/copies.conf"
    settings = conf.read(source)
    return settings.source, settings.values()


def guard_choice_limit() -> int:
    """Read the branch limit, using the repository setting for older configuration files."""
    path, values = config_settings()
    if "guard_choice_limit" not in values:
        path = conf.repository_root() / "config/copies.conf"
        values = conf.read(path).values()
    try:
        limit = int(values["guard_choice_limit"])
        if limit <= 0:
            raise ValueError("guard_choice_limit must be positive")
    except (KeyError, ValueError) as error:
        raise CopyError(f"{path}: invalid copies configuration: {error}") from error
    return limit


def load_config() -> CopiesConfiguration:
    path, values = config_settings()
    try:
        registry = Path(values["remote_registry"]).expanduser()
        git_timeout = float(values["git_timeout_seconds"])
        guard_timeout = float(values["guard_timeout_seconds"])
        if not registry.is_absolute():
            raise ValueError("remote_registry must be absolute")
        if any(not math.isfinite(value) or value <= 0 for value in (git_timeout, guard_timeout)):
            raise ValueError("git_timeout_seconds and guard_timeout_seconds must be finite and positive")
    except (KeyError, ValueError) as error:
        raise CopyError(f"{path}: invalid copies configuration: {error}") from error
    allow_list = {key.removeprefix("allow."): reason for key, reason in values.items()
                  if key.startswith("allow.") and reason}
    return CopiesConfiguration(registry.resolve(), git_timeout, guard_timeout, allow_list)


@dataclass(frozen=True)
class OrdinaryCopyRemoval:
    """The request does not use a retirement receipt."""


ORDINARY_COPY_REMOVAL = OrdinaryCopyRemoval()


class RemoteRemoval(Enum):
    KEEP = "keep"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class RemoteMirror:
    """An owner's registered repository copy on a remote host."""

    owner: str
    repository: SelectedRepository
    host: str
    path: str
    session: str
    removal: RemoteRemoval = RemoteRemoval.KEEP
    task: str = ""
    retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL


@dataclass(frozen=True)
class RemoteFixedFolder:
    """A live holder's registration for a persistent build folder."""

    owner: str
    repository: SelectedRepository
    host: str
    path: str
    session: str


RemoteFolderRegistration = RemoteMirror | RemoteFixedFolder


@dataclass(frozen=True)
class HolderNotRecorded:
    """The record does not identify the process that holds the current lease."""


def remote_registry() -> Path:
    return load_config().remote_registry


def remote_key(host: str, path: str) -> str:
    return hashlib.sha256(f"{host}\0{path}".encode()).hexdigest()


def remote_record_path(mirror: RemoteFolderRegistration) -> Path:
    return remote_registry() / (remote_key(mirror.host, mirror.path) + ".json")


def remote_lease_path(mirror: RemoteFolderRegistration) -> Path:
    return remote_registry() / (remote_key(mirror.host, mirror.path) + ".lease")


def remote_holder_process_fields(pid: int) -> dict[str, str]:
    """Read the process identity fields required to name a lease holder."""
    start = process_start.process_start(pid)
    if not isinstance(start, process_start.Started):
        return {}
    if sys.platform == "darwin":
        return {"holder_start": start.start}
    try:
        return {"holder_start": start.start, "holder_boot_id": boot_identity()}
    except (OSError, ValueError):
        return {}


def registered_lease_session(mirror: RemoteFolderRegistration, pid: int) -> str | HolderNotRecorded:
    """Read the session if the registration matches the live process."""
    try:
        raw = cast(object, json.loads(remote_record_path(mirror).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return HolderNotRecorded()
    if not isinstance(raw, dict):
        return HolderNotRecorded()
    fields = cast(dict[str, object], raw)
    session = fields.get("session")
    recorded_pid = fields.get("holder_pid")
    if type(recorded_pid) is not int or recorded_pid != pid or not isinstance(session, str):
        return HolderNotRecorded()
    process_fields = remote_holder_process_fields(pid)
    if not process_fields or any(fields.get(key) != value for key, value in process_fields.items()):
        return HolderNotRecorded()
    return session


def held_remote_mirrors() -> tuple[floor_claims.HeldMirror, ...]:
    """Read the kernel lock table for all registered folders."""
    from scripts.mac_test import floor_claims

    devices: list[tuple[RemoteFolderRegistration, str]] = []
    for mirror in remote_registrations():
        try:
            devices.append((mirror, file_lock.device_key(remote_lease_path(mirror))))
        except OSError:
            continue
    try:
        pids = file_lock.held_flock_pids([device for _, device in devices])
    except OSError:
        return ()
    held: list[floor_claims.HeldMirror] = []
    for mirror, device in devices:
        if (pid := pids.get(device)) is not None:
            session = registered_lease_session(mirror, pid)
            held.append(floor_claims.HeldMirror(floor_claims.MirrorIdentity(mirror.host, mirror.path),
                                               session if isinstance(session, str) else ""))
    return tuple(held)


def decode_remote_registration(record: str) -> RemoteFolderRegistration:
    raw = cast(object, json.loads(record))
    if not isinstance(raw, dict):
        raise ValueError("expected a remote folder record")
    fields = cast(dict[str, object], raw)
    values = [fields.get(key) for key in ("owner", "repo", "host", "path", "session")]
    if not all(isinstance(value, str) for value in values):
        raise ValueError("invalid remote folder record")
    unit, repo, host, remote, session = cast(list[str], values)
    kind = fields.get("kind", "remote-mirror")
    if kind == "remote-fixed-folder":
        return RemoteFixedFolder(unit, SelectedRepository(repo), host, remote, session)
    if kind != "remote-mirror":
        raise ValueError("invalid remote folder kind")
    task = fields.get("task", "")
    if not isinstance(task, str):
        raise ValueError("invalid remote mirror task")
    retirement: staff.RetiredCopyCleanupRequest | OrdinaryCopyRemoval = ORDINARY_COPY_REMOVAL
    if "retirement_cleanup" in fields:
        match fields["retirement_cleanup"]:
            case {"token": str(token), "machine": str(machine)}:
                retirement = retirement_mirror_request(unit, token, machine)
            case _:
                raise ValueError("invalid deferred mirror cleanup authorization")
    return RemoteMirror(unit, SelectedRepository(repo), host, remote, session,
                        RemoteRemoval(fields.get("removal", "keep")), task=task, retirement=retirement)


def decode_remote_mirror(record: str) -> RemoteMirror:
    mirror = decode_remote_registration(record)
    if not isinstance(mirror, RemoteMirror):
        raise ValueError("expected a remote mirror record")
    return mirror


def read_remote_mirror(path: Path) -> RemoteMirror:
    """Decode one registry record without scanning other records."""
    try:
        return decode_remote_mirror(path.read_text())
    except (OSError, ValueError) as error:
        raise CopyError(f"{path}: repair remote mirror record: {error}") from error


def read_remote_registration(path: Path) -> RemoteFolderRegistration:
    """Read a registry record. Propagate absence if a holder removes it."""
    try:
        return decode_remote_registration(path.read_text())
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as error:
        raise CopyError(f"{path}: repair remote folder record: {error}") from error


def remote_registrations(scope: RepositoryScope = ALL_REPOSITORIES) -> list[RemoteFolderRegistration]:
    found: list[RemoteFolderRegistration] = []
    for path in sorted(remote_registry().glob("*.json")):
        try:
            mirror = read_remote_registration(path)
        except FileNotFoundError:
            continue
        if isinstance(scope, AllRepositories) or scope.name == mirror.repository.name:
            found.append(mirror)
    return found


def remote_mirrors(scope: RepositoryScope = ALL_REPOSITORIES) -> list[RemoteMirror]:
    return [mirror for mirror in remote_registrations(scope) if isinstance(mirror, RemoteMirror)]


def retirement_mirror_request(owner: str, token: str, machine: str) -> staff.RetiredCopyCleanupRequest:
    from scripts.production import staff

    selected = staff.copy_owner(owner)
    if isinstance(selected, staff.RoleCopyOwner):
        raise ValueError("retired copy cleanup requires a staff owner")
    return staff.RetiredCopyCleanupRequest(selected.row_id, token, machine)
