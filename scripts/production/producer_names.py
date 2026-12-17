"""Find producer names in code and config, so a producer rename needs no code change (List 3016)."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import override

from scripts.production import staff
from scripts.production.development_roles import base_kind

ROOT = Path(__file__).resolve().parents[2]
# The command file commands/producer/morty.md keeps its name, so a name after "producer:" or "producer/" is that
# command, not a producer reference.
_COMMAND = r"(?<!producer:)(?<!producer/)"


@dataclass(frozen=True)
class NameHit:
    path: PurePosixPath
    line: int
    text: str

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.text.strip()}"


def name_pattern(names: Iterable[str]) -> re.Pattern[str]:
    """Match each name as a whole word: "brainstorm" and "morty-answering" are no match."""
    words = sorted({name.casefold() for name in names}, key=len, reverse=True)
    if not words:
        raise ValueError("no producer names to find")
    return re.compile(_COMMAND + r"(?<![\w-])(?:" + "|".join(map(re.escape, words)) + r")(?![\w-])", re.IGNORECASE)


def is_test_path(path: PurePosixPath) -> bool:
    """Tests and their support files may hold names as data that the test makes itself."""
    name = path.name
    return (name.startswith("test_") or ".test." in name or "test_support" in name or name == "conf_fixture.py"
            or any(part in ("tests", "fixtures") for part in path.parts[:-1]))


def is_config_path(path: PurePosixPath) -> bool:
    return path.parts[:1] == ("config",)


def is_code_path(path: PurePosixPath) -> bool:
    """Code is every tracked file outside docs, config and tests."""
    return path.parts[:1] != ("docs",) and not is_config_path(path) and not is_test_path(path)


def tracked_files(root: Path) -> list[PurePosixPath]:
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
    return [PurePosixPath(name) for name in listed.decode().split("\0") if name]


def name_hits(root: Path, paths: Iterable[PurePosixPath], names: Iterable[str]) -> list[NameHit]:
    """List each line of a text file that holds a name."""
    pattern = name_pattern(names)
    hits: list[NameHit] = []
    for path in paths:
        try:
            text = (root / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        hits.extend(NameHit(path, number, line) for number, line in enumerate(text.splitlines(), 1)
                    if pattern.search(line))
    return hits


def producer_names(record: staff.StaffSnapshot) -> frozenset[str]:
    """The current and former names of every producer row, retired rows included."""
    return frozenset(name for row in record.all_rows if base_kind(row.kind) == "producer"
                     for name in row.current_and_former_names)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.parse_args(argv)
    names = producer_names(staff.snapshot())
    paths = tracked_files(ROOT)
    code = name_hits(ROOT, filter(is_code_path, paths), names)
    config = name_hits(ROOT, filter(is_config_path, paths), names)
    for heading, hits in (("code", code), ("config", config)):
        print(f"{heading}: {len(hits)} lines name a producer")
        for hit in hits:
            print(f"  {hit}")
    return 1 if code or config else 0


if __name__ == "__main__":
    sys.exit(main())
