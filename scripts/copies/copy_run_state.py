"""The queue decoder reads these types when a copy command resumes."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from scripts.lib import build_folders
from scripts.lib.folder_publication import PublicationKey


@dataclass(frozen=True)
class CopyAdmissionRelease:
    path: Path
    episode: str
    since: float
    grant: str
    gate_request: str


@dataclass(frozen=True)
class CopyPublicationHold:
    keys: tuple[PublicationKey, ...]
    state: Path
    descriptors: tuple[int, ...]


@dataclass(frozen=True)
class CopyPlacementRetry:
    previous_attempt: str
    gate_status: int
    notice: str


@dataclass(frozen=True)
class CopyRunWait:
    owner: int
    original: Path
    arguments: tuple[str, ...]
    command: tuple[str, ...]
    tree: Path
    pin: Path
    output: str
    status: Path
    locks: tuple[int, ...]
    retained: tuple[int, ...]
    assignments: dict[str, str]
    environment: dict[str, str]
    before: tuple[dict[str, str], ...]
    releases: tuple[build_folders.FolderRelease, ...]
    admission: CopyAdmissionRelease | None
    publication: CopyPublicationHold | None
    retry: CopyPlacementRetry | None = None
