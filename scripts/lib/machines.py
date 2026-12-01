"""Read the machine names from configuration.

Scripts get each machine name from this module, never from a literal. The test
scripts/lint/test_machine_names_from_config.py refuses a literal machine name.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from scripts.lib import conf


class MachineConfigError(ValueError):
    """The machine configuration does not name one machine for a role."""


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


def workstations() -> tuple[Workstation, ...]:
    """Read the workstations of machines.conf in their configured order."""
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


def home_machine() -> str:
    """Return the machine that runs the build queue: the one local target of build_targets.conf."""
    registry = conf.read("build_targets")
    names = tuple(name.strip() for name in registry.text("targets").split(","))
    local = tuple(name for name in names if registry.text(f"kind.{name}") == "local")
    if len(local) != 1:
        raise MachineConfigError(f"build_targets: expected one local target, found {len(local)}")
    home = local[0]
    if home not in {workstation.alias for workstation in workstations()}:
        raise MachineConfigError(f"build_targets: local target {home!r} is not an alias in machines.conf")
    return home
