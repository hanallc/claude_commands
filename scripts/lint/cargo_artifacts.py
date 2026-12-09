"""Read Cargo artifact messages for prebuild and Verify."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import cast

if __name__ == "__main__":
    with (Path(__file__).resolve().parents[1] / "lib/package_root.py").open() as package_root:
        exec(package_root.read(), {"__file__": package_root.name})

from scripts.direct.verify_metadata import CargoMetadata, require_package

LIBRARY_KINDS = frozenset({"lib", "rlib", "dylib", "cdylib", "staticlib", "proc-macro"})


@dataclass(frozen=True)
class CompilerArtifact:
    package: str
    target: str | None
    kinds: tuple[object, ...]
    compiled_as_test: bool
    executable: str | None
    filenames: tuple[str, ...]


def package_name(package_id: str) -> str:
    """Read the package name from an old or current Cargo package ID."""
    old_form = re.fullmatch(r"(\S+) \S+ \(.*\)", package_id)
    if old_form is not None:
        return old_form.group(1)
    source, _, fragment = package_id.partition("#")
    if "@" in fragment:
        return fragment.rpartition("@")[0]
    return source.partition("?")[0].rstrip("/").rpartition("/")[2]


def compiler_artifacts(lines: Iterable[str]) -> Iterator[CompilerArtifact]:
    for line in lines:
        try:
            message: object = json.loads(line)  # pyright: ignore[reportAny]
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        fields = cast(dict[str, object], message)
        package_id, target_info = fields.get("package_id"), fields.get("target")
        if (fields.get("reason") != "compiler-artifact" or not isinstance(package_id, str)
                or not isinstance(target_info, dict)):
            continue
        target_fields = cast(dict[str, object], target_info)
        name, kinds = target_fields.get("name"), target_fields.get("kind")
        if not isinstance(kinds, list):
            continue
        profile, executable, filenames = fields.get("profile"), fields.get("executable"), fields.get("filenames")
        compiled_as_test = isinstance(profile, dict) and cast(dict[str, object], profile).get("test") is True
        names = cast(list[object], filenames) if isinstance(filenames, list) else ()
        yield CompilerArtifact(
            package_name(package_id), name if isinstance(name, str) else None, tuple(cast(list[object], kinds)),
            compiled_as_test, executable if isinstance(executable, str) else None,
            tuple(name for name in names if isinstance(name, str)),
        )


def runnable_harnesses(lines: Iterable[str], package: str, target: str, kinds: list[str]) -> set[str]:
    paths: set[str] = set()
    target_kinds = tuple(kinds)
    for artifact in compiler_artifacts(lines):
        path = artifact.executable
        if (artifact.package != package or artifact.target != target or artifact.kinds != target_kinds
                or not artifact.compiled_as_test or path is None):
            continue
        if any(character in path for character in "\r\n\0"):
            continue
        if os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK):
            paths.add(path)
    return paths


def main(arguments: list[str]) -> int:
    capture, package, selector, name = arguments
    metadata = cast(CargoMetadata, json.load(sys.stdin))
    targets = require_package(metadata, package)["targets"]
    if selector == "lib":
        selected = [target for target in targets if LIBRARY_KINDS.intersection(target["kind"])]
    else:
        selected = [target for target in targets if target["name"] == name and "bin" in target["kind"]]
    if len(selected) != 1:
        flag = "--lib" if selector == "lib" else f"--bin {name}"
        print(f"verify.sh: expected one target for {package} {flag}, found {len(selected)}", file=sys.stderr)
        return 2
    target, = selected
    try:
        with Path(capture).open(encoding="utf-8", errors="replace") as lines:
            paths = runnable_harnesses(lines, package, target["name"], target["kind"])
    except OSError as error:
        print(f"verify.sh: cannot read Cargo artifacts: {error}", file=sys.stderr)
        return 1
    if len(paths) != 1:
        print(f"verify.sh: expected one runnable test harness for {package}/{target['name']}, found {len(paths)}",
              file=sys.stderr)
        return 1
    path, = paths
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
