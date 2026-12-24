"""Read the machine names from configuration.

Scripts get each machine name from this module, never from a literal. The test
scripts/lint/test_machine_names_from_config.py refuses a literal machine name.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from scripts.lib import conf


@dataclass(frozen=True)
class Workstation:
    alias: str
    platform: str
    host_names: tuple[str, ...]


@dataclass(frozen=True)
class MachineAlias:
    alias: str


@dataclass(frozen=True)
class MachineNameRefused:
    reason: str


def workstations(configured: conf.ConfigRead | None = None) -> tuple[Workstation, ...]:
    """Read the workstations of machines.conf, or of configured, in their configured order."""
    if configured is None:
        configured = conf.read("machines")
    return tuple(Workstation(alias, configured.text(f"{alias}.platform"), configured.words(f"{alias}.hosts"))
                 for alias in configured.words("aliases"))


def machine_alias(name: str) -> MachineAlias | MachineNameRefused:
    """Resolve a configured alias or host name without regard to case."""
    configured = workstations()
    for workstation in configured:
        if name.casefold() in {value.casefold() for value in (workstation.alias, *workstation.host_names)}:
            return MachineAlias(workstation.alias)
    accepted = dict.fromkeys(value for workstation in configured
                             for value in (workstation.alias, *workstation.host_names))
    return MachineNameRefused(f"unknown machine {name!r}; accepted names: {', '.join(accepted)}")


def _platform() -> str:
    return "darwin" if sys.platform == "darwin" else "linux"


def this_machine() -> str:
    """Return the alias of this workstation."""
    platform = _platform()
    return next(workstation.alias for workstation in workstations() if workstation.platform == platform)


def other_machine() -> str:
    """Return the alias of the workstation other than this one."""
    platform = _platform()
    return next(workstation.alias for workstation in workstations() if workstation.platform != platform)
