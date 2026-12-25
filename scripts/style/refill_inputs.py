"""Identify refill inputs and the ripgrep configuration for site listings."""

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class UnstoredFact:
    """The immutable input has no completed fact for this reader."""


def input_identity(value: object) -> str:
    """Name exact inputs independently of a mutable revision role."""
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


class RegexConfigState(Enum):
    """Distinguish absent, missing, and readable ripgrep configuration files."""

    UNSET = "unset"
    MISSING = "missing"
    PRESENT = "present"


@dataclass(frozen=True)
class RegexConfiguration:
    """Describe the current ripgrep configuration and its ignore files."""

    path: str
    state: RegexConfigState
    content: bytes
    ignore_files: tuple[str, ...]


def regex_configuration() -> RegexConfiguration:
    """Read the external ripgrep configuration at the current observation."""
    path = os.environ.get("RIPGREP_CONFIG_PATH", "")
    if not path:
        return RegexConfiguration(path, RegexConfigState.UNSET, b"", ())
    try:
        content = Path(path).read_bytes()
    except FileNotFoundError:
        return RegexConfiguration(path, RegexConfigState.MISSING, b"", ())
    arguments = tuple(line for line in content.decode().splitlines() if line and not line.startswith("#"))
    ignores: list[str] = []
    for index, argument in enumerate(arguments):
        if argument == "--ignore-file" and index + 1 < len(arguments):
            ignores.append(arguments[index + 1])
        elif argument.startswith("--ignore-file="):
            ignores.append(argument.removeprefix("--ignore-file="))
    return RegexConfiguration(path, RegexConfigState.PRESENT, content, tuple(ignores))


@lru_cache(maxsize=8)
def _file_digest(path: str, state: tuple[int, int, int, int, int]) -> str:
    """Hash a file once for each state. A write to the file sets a new change time, so the state changes."""
    _ = state  # The state is only the cache key.
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def regex_tool_identity() -> str:
    """Hash ripgrep and its current external configuration."""
    executable = shutil.which("rg") or "rg"
    status = Path(executable).stat()
    tool = _file_digest(executable, (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns))
    config = regex_configuration()
    external = tuple((path, hashlib.sha256(Path(path).read_bytes()).hexdigest())
                     for path in config.ignore_files if Path(path).is_absolute())
    return input_identity((executable, tool, config.path, config.state.value,
                           hashlib.sha256(config.content).hexdigest(), external))
