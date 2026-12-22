"""Print verify.sh's setup lines: dev features, then the test environment policy.

Usage: dev_features.py <Cargo.toml> <verify command>

Line 1 is `workspace.metadata.dev.features` joined with commas. A `test` or
`final` command adds three lines from the result environment policy: the
forwarded names, the prefixes, and the fixed NAME=value pairs. A fifth line
gives `workspace.metadata.dev.claude_checkout`: the variable name, then the
packages whose tests read a ~/.claude checkout from it. verify.sh runs this in
its per-run helper, so it starts no Python process of its own.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import re
import sys
import tomllib
from pathlib import Path
from typing import cast


CLAUDE_CHECKOUT_ERROR = ("verify.sh: workspace.metadata.dev.claude_checkout must be a table with a variable name "
                         + "and a list of package names")
VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PACKAGE_NAME = re.compile(r"[A-Za-z0-9_-]+")


def dev_table(manifest: Path) -> dict[str, object]:
    """Read `workspace.metadata.dev`; a missing manifest has an empty table."""
    try:
        with manifest.open("rb") as source:
            value: object = tomllib.load(source)
    except FileNotFoundError:
        return {}
    for key in ("workspace", "metadata", "dev"):
        if not isinstance(value, dict):
            raise ValueError("expected a table")
        value = cast(dict[str, object], value).get(key, {})
    if not isinstance(value, dict):
        raise ValueError("expected a table")
    return cast(dict[str, object], value)


def dev_features(manifest: Path) -> list[str]:
    """Read the dev feature names; a missing manifest has none."""
    features = dev_table(manifest).get("features", [])
    if not isinstance(features, list):
        raise ValueError("expected a list of strings")
    names: list[str] = []
    for name in cast(list[object], features):
        if not isinstance(name, str):
            raise ValueError("expected a list of strings")
        names.append(name)
    return names


def claude_checkout(manifest: Path) -> list[str]:
    """Read the variable for a ~/.claude checkout, then the packages whose tests read it."""
    value = dev_table(manifest).get("claude_checkout")
    if value is None:
        return []
    if not isinstance(value, dict):
        raise ValueError("expected a table")
    table = cast(dict[str, object], value)
    variable, packages = table.get("variable"), table.get("packages")
    if (set(table) != {"variable", "packages"} or not isinstance(variable, str)
            or not VARIABLE_NAME.fullmatch(variable) or not isinstance(packages, list) or not packages):
        raise ValueError("expected a variable name and a list of package names")
    names = [variable]
    for name in cast(list[object], packages):
        if not isinstance(name, str) or not PACKAGE_NAME.fullmatch(name):
            raise ValueError("expected a list of package names")
        names.append(name)
    return names


def main(argv: list[str]) -> int:
    manifest, command = Path(argv[0]), argv[1] if len(argv) > 1 else ""
    try:
        features = dev_features(manifest)
    except (OSError, ValueError):
        print("verify.sh: workspace.metadata.dev.features must be a list of strings", file=sys.stderr)
        return 2
    print(",".join(features))
    if command in ("test", "final"):
        from scripts.direct.result_environment import read_policy

        policy = read_policy()
        print(" ".join(policy.forwarded_names))
        print(" ".join(policy.prefixes))
        print(" ".join(name + "=" + value for name, value in policy.fixed))
        try:
            checkout = claude_checkout(manifest)
        except ValueError:
            print(CLAUDE_CHECKOUT_ERROR, file=sys.stderr)
            return 2
        print(" ".join(checkout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
