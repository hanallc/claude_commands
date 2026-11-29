"""Read the copies configuration file without the rest of copies."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path

from scripts.build_queue.copy_owners import CopyError
from scripts.lib import conf


@dataclass(frozen=True)
class CopiesConfiguration:
    remote_registry: Path
    git_timeout_seconds: float
    guard_timeout_seconds: float
    allow_list: dict[str, str]


def config_settings() -> tuple[Path, dict[str, str]]:
    path = Path(os.environ.get("COPIES_CONFIG") or Path(__file__).resolve().parents[2] / "config/copies.conf")
    path = path.expanduser()
    return path, conf.read(path).values()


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


def guard_choice_limit() -> int:
    """Read the branch limit, using the repository setting for older configuration files."""
    path, values = config_settings()
    if "guard_choice_limit" not in values:
        path = Path(__file__).resolve().parents[2] / "config/copies.conf"
        values = conf.read(path).values()
    try:
        limit = int(values["guard_choice_limit"])
        if limit <= 0:
            raise ValueError("guard_choice_limit must be positive")
    except (KeyError, ValueError) as error:
        raise CopyError(f"{path}: invalid copies configuration: {error}") from error
    return limit
