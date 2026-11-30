"""Read machine names from configuration, so no script names a machine in its code."""

from __future__ import annotations

from scripts.lib import conf


def home_machine() -> str:
    """Return the machine that runs the build queue: the one target of kind local in build_targets.conf.

    The name must also be a workstation alias in machines.conf. A test configuration without these files reads the
    repository files.
    """
    targets = conf.read_or_repository("build_targets")
    names = (name.strip() for name in targets.text("targets").split(","))
    local = [name for name in names if targets.text(f"kind.{name}") == "local"]
    if len(local) != 1:
        raise conf.Unusable(f"build_targets: targets: expected one target of kind local, found {len(local)}")
    name = local[0]
    if name not in conf.read_or_repository("machines").words("aliases"):
        raise conf.Unusable(f"machines: aliases: the local target {name!r} is not a workstation alias")
    return name


def host_names(alias: str) -> tuple[str, ...]:
    """Return the host names of one workstation alias in machines.conf."""
    return conf.read_or_repository("machines").words(f"{alias}.hosts")
