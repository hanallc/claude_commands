"""The stores that a sealed copy of the List holds."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import Enum
from fnmatch import translate
from functools import cache
from pathlib import Path, PurePosixPath

from scripts.lib import conf

CONFIG = "list_copy"
STORE_PREFIX = "store."
CHECKOUT_PREFIX = "checkout."


@cache
def _pattern(patterns: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join(translate(pattern) for pattern in patterns) or "(?!)")


def _matches(relative: PurePosixPath, patterns: tuple[str, ...]) -> bool:
    """Report if a pattern matches the path or a folder above it."""
    matches, shown = _pattern(patterns).match, ""
    for part in relative.parts:
        shown = f"{shown}/{part}" if shown else part
        if matches(part) or matches(shown):
            return True
    return False


@dataclass(frozen=True)
class Store:
    """One file or folder of the real List. With `only`, a folder store holds only the paths that match."""
    name: str
    path: Path
    leave_out: tuple[str, ...] = ()
    only: tuple[str, ...] = ()

    def leaves_out(self, relative: PurePosixPath) -> bool:
        """Report if the store leaves out this path and, for a folder, all in it."""
        return _matches(relative, self.leave_out)

    def holds(self, relative: PurePosixPath) -> bool:
        return not self.leaves_out(relative) and (not self.only or _matches(relative, self.only))


@dataclass(frozen=True)
class EmptyCheckout:
    """A main checkout with no commit, and the path of each of its worktrees by branch."""
    path: Path
    worktrees: tuple[tuple[str, Path], ...] = ()


class PrivateStores(Enum):
    ALL = "copy all stores for each run"


@dataclass(frozen=True)
class BaseSettings:
    folder: Path
    max_age_minutes: float
    stores: tuple[Store, ...]


@dataclass(frozen=True)
class CopySettings:
    library_address: str
    library_timeout: float
    stores: tuple[Store, ...]
    checkouts: tuple[EmptyCheckout, ...] = ()
    base: BaseSettings | PrivateStores = PrivateStores.ALL


@dataclass(frozen=True)
class ProofSettings:
    """The places the box must not reach and the time limit for the proof."""
    ssh_target: str
    internet_address: str
    limit_seconds: float


def read_proof() -> ProofSettings:
    settings = conf.read(CONFIG)
    return ProofSettings(settings.text("proof_ssh_target"), settings.text("proof_internet_address"),
                         settings.number("proof_limit_seconds"))


def wait_seconds() -> float:
    """Read only the time limit of one wait. A machine without the proof settings also waits."""
    return conf.read(CONFIG).number("proof_wait_seconds")


def read_stores(settings: conf.ConfigRead) -> tuple[Store, ...]:
    """Read the store rows of a config and check that no store holds another store."""
    keys = settings.keys()
    stores: list[Store] = []
    for key in keys:
        if not key.startswith(STORE_PREFIX):
            continue
        name = key.removeprefix(STORE_PREFIX)
        path = Path(settings.text(key)).expanduser()
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{key}: use an absolute path or a path with ~")
        excluded, only = f"leave_out.{name}", f"only.{name}"
        stores.append(Store(name, path, settings.words(excluded) if excluded in keys else (),
                            settings.words(only) if only in keys else ()))
    return checked_stores(tuple(stores))


def checked_stores(stores: tuple[Store, ...]) -> tuple[Store, ...]:
    for store in stores:
        for other in stores:
            if store is not other and other.path.is_relative_to(store.path):
                raise ValueError(f"store {store.name} holds store {other.name}: keep one of them")
    return stores


def with_productions(settings: CopySettings, staff_file: Path) -> CopySettings:
    """Read the copied staff file and the local merge checkouts before the box starts."""
    from scripts.agents import remote
    from scripts.production import session_staff, staff
    from scripts.production.development_roles import base_kind

    snapshot = staff.decode_authority_snapshot(staff_file.read_text(encoding="utf-8"))
    machine = remote.local_machine()
    documents = {row.doc.path: Store(f"document_{row.id}", row.doc.path) for row in snapshot.all_rows
                 if base_kind(row.kind) == "showrunner" and isinstance(row.doc, staff.LiveDoc) and row.doc.machine == machine}
    worktrees: dict[Path, dict[Path, str]] = {checkout.path.resolve(): {} for checkout in settings.checkouts}
    stores = list(settings.stores)
    for path, document in documents.items():
        if ".." in path.parts:
            raise ValueError(f"invalid production document path: {path}")
        if not path.is_file():
            raise FileNotFoundError(f"store {document.name} is missing: {path}")
        if not any(path == store.path or (path.is_relative_to(store.path)
                   and store.holds(PurePosixPath(path.relative_to(store.path)))) for store in settings.stores):
            stores.append(document)
        merge = session_staff.production_merge_git(path, path.read_text(encoding="utf-8").splitlines())
        if merge.folder == merge.repository:
            continue
        if merge.repository not in worktrees:
            raise ValueError(f"{path}: no checkout row for the main checkout {merge.repository}")
        worktrees[merge.repository][merge.folder] = merge.branch
    checkouts = tuple(EmptyCheckout(main, tuple((branch, folder) for folder, branch in branches.items()))
                      for main, branches in worktrees.items())
    return replace(settings, stores=checked_stores(tuple(stores)), checkouts=checkouts)


def read() -> CopySettings:
    """Read the settings of the copy."""
    settings = conf.read(CONFIG)
    stores = read_stores(settings)
    checkouts = tuple(_checkout(settings.words(key)) for key in settings.keys() if key.startswith(CHECKOUT_PREFIX))
    names = set(settings.words("shared_copy.stores") if "shared_copy.stores" in settings.keys() else ())
    base: BaseSettings | PrivateStores = PrivateStores.ALL
    if names:
        shared = tuple(store for store in stores if store.name in names)
        if missing := names.difference(store.name for store in shared):
            raise ValueError(f"shared_copy.stores: no store row for {', '.join(sorted(missing))}")
        folder = Path(settings.text("shared_copy.folder")).expanduser()
        if not folder.is_absolute() or ".." in folder.parts:
            raise ValueError("shared_copy.folder: use an absolute path or a path with ~")
        base = BaseSettings(folder, settings.number("shared_copy.max_age_minutes"), shared)
    return CopySettings(settings.text("library_address"), settings.number("library_timeout_seconds"), stores,
                        checkouts, base)


def _checkout(words: tuple[str, ...]) -> EmptyCheckout:
    if len(words) != 1:
        raise ValueError("each checkout row must name one main checkout")
    return EmptyCheckout(Path(words[0]).expanduser())
