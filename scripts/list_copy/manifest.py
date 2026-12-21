"""The stores that a sealed copy of the List holds."""
from __future__ import annotations

import re
from dataclasses import dataclass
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


@dataclass(frozen=True)
class CopySettings:
    library_address: str
    library_timeout: float
    stores: tuple[Store, ...]
    checkouts: tuple[EmptyCheckout, ...] = ()


@dataclass(frozen=True)
class ProofSettings:
    """The staff that the scripted roles of the proof use, and the real places that the box must not reach."""
    producer: str
    member: str
    ssh_target: str
    internet_address: str
    wait_seconds: float
    limit_seconds: float


def read_proof() -> ProofSettings:
    settings = conf.read(CONFIG)
    return ProofSettings(settings.text("proof_producer"), settings.text("proof_member"),
                         settings.text("proof_ssh_target"), settings.text("proof_internet_address"),
                         settings.number("proof_wait_seconds"), settings.number("proof_limit_seconds"))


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
    for store in stores:
        for other in stores:
            if store is not other and other.path.is_relative_to(store.path):
                raise ValueError(f"store {store.name} holds store {other.name}: keep one of them")
    return tuple(stores)


def read() -> CopySettings:
    """Read the settings of the copy."""
    settings = conf.read(CONFIG)
    return CopySettings(settings.text("library_address"), settings.number("library_timeout_seconds"), read_stores(settings),
                        tuple(_checkout(settings.words(key)) for key in settings.keys() if key.startswith(CHECKOUT_PREFIX)))


def _checkout(words: tuple[str, ...]) -> EmptyCheckout:
    pairs = (word.partition(":") for word in words[1:])
    return EmptyCheckout(Path(words[0]).expanduser(),
                         tuple((branch, Path(path).expanduser()) for branch, _, path in pairs))
