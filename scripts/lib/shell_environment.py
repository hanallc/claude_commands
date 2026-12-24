"""Keep the environment of a command equal when a small shell stands before it (List 2710)."""

from __future__ import annotations

import os
from collections.abc import Mapping

# Bash changes these names of its environment.
SHELL_NAMES = ("SHLVL", "_", "PWD", "OLDPWD", "SHELLOPTS", "BASHOPTS", "IFS")


def saved_shell_names() -> dict[str, str]:
    """Return the present value of each name that Bash changes."""
    return {name: os.environ[name] for name in SHELL_NAMES if name in os.environ}


def restore_shell_names(saved: Mapping[str, str]) -> None:
    """Give this process the values from before the shell."""
    for name in SHELL_NAMES:
        _ = os.environ.pop(name, None)
    os.environ.update(saved)


def keep_descriptors(kept: frozenset[int]) -> None:
    """Close every descriptor above 2 that is not `kept` when this process replaces itself."""
    for descriptor in map(int, os.listdir("/dev/fd")):
        if descriptor > 2:
            try:
                os.set_inheritable(descriptor, descriptor in kept)
            except OSError:  # The list names its own descriptor, which is closed now.
                pass
