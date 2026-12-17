"""Find producer, showrunner and unit names in code and config, so a rename needs no code change.

List 3016 removed the producer names. List 3019 removed the showrunner and unit names; `--sessions` finds those.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast, override

from scripts.build_targets import target_config
from scripts.lib import machines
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


# A command loads a doc that it names, such as `~/.claude/docs/direct/phase_end.md` or `docs/direct/phase_end.md`.
_NAMED_DOC = re.compile(r"(?<![\w.-])(docs/[\w./-]+\.md)")


def command_docs(root: Path, paths: Iterable[PurePosixPath]) -> frozenset[PurePosixPath]:
    """The docs that a command file names, and the docs that those docs name: agents act on them as commands."""
    tracked = frozenset(paths)
    found: set[PurePosixPath] = set()
    readers = [path for path in tracked if path.parts[:1] == ("commands",)]
    while readers:
        try:
            text = (root / readers.pop()).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for match in _NAMED_DOC.finditer(text):
            doc = PurePosixPath(match.group(1))
            if doc in tracked and doc not in found:
                found.add(doc)
                readers.append(doc)
    return frozenset(found)


def code_paths(root: Path, paths: Sequence[PurePosixPath]) -> list[PurePosixPath]:
    """Code files, with the docs that commands load."""
    loaded = command_docs(root, paths)
    return [path for path in paths if is_code_path(path) or path in loaded]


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


# Showrunner and unit names that also mean a repository, a branch or a common word.
# The scan does not look for them. Each value says what the name means outside staff.
# machine_names() gives the names that also mean a machine.
SESSION_LEFT_OUT: dict[str, str] = {
    "aws": "a build target and its machines",
    "hana": "a repository and its app",
    "hanadocs": "a repository",
    "cargo-liner": "a repository",
    "cargo-liner-style": "a repository folder in config/rust_roots.txt",
    "cargo-liner-style-modules": "a repository folder in config/rust_roots.txt",
    "cargo-liner-style-names": "a repository folder in config/rust_roots.txt",
    "cargo-liner-style-types": "a repository folder in config/rust_roots.txt",
    "cargo-liner-style-values": "a repository folder in config/rust_roots.txt",
    "berth": "a tool and its Python package",
    "typesafe": "a web service",
    "postmaster": "the message service and its plugin",
    "unit-board": "a plugin",
    "sdlc": "a merge branch in config/gate.conf and a change list key",
    "builds": "a merge branch in config/gate.conf and a common word",
    "trunk": "a common word for the merge branch",
    "builds-report": "a live settings reader key",
    "admin-console": "a browser storage key",
    "bevy-upgrade": "the sender name and state folder of the Bevy upgrade tool",
    "aws-unit": "a stored requester key of the For you actions",
    "test-threads": "a cargo test option",
    **dict.fromkeys(("report", "review", "accounts", "queue", "style", "verify", "errors", "agents", "phases",
                     "panes", "roles", "studio", "port", "startup", "screenshot", "models", "efficiency",
                     "resources", "followups", "research", "messaging", "demo", "ups", "assembly", "security",
                     "widget", "benchmark", "wednesday", "experiments", "fastest", "fps", "devtools"),
                    "a common word"),
}
# Data files copied from live records; their names are record data, not rules.
RECORD_COPIES = frozenset({"builds_page_real_rows.json", "memory_page_proof.mjs", "queue_fixture.py",
                           "fake_unit_host.py", "push_catalog.py", "push_texts_reviewed.json"})


def machine_names() -> frozenset[str]:
    """The home machine and each configured host name, from the source that the machine name lint uses."""
    names = [target_config.local_target().name,
             *(name for workstation in machines.workstations() for name in workstation.host_names)]
    return frozenset(name.casefold() for name in names if name)


def session_names(record: staff.StaffSnapshot) -> frozenset[str]:
    """The current and former names of every showrunner and unit row, less machine names and SESSION_LEFT_OUT."""
    left_out = machine_names() | SESSION_LEFT_OUT.keys()
    return frozenset(name for row in record.all_rows if base_kind(row.kind) in ("showrunner", "unit")
                     for name in row.current_and_former_names if name.casefold() not in left_out)


def producer_names(record: staff.StaffSnapshot) -> frozenset[str]:
    """The current and former names of every producer row, retired rows included, casefolded."""
    return frozenset(name.casefold() for row in record.all_rows if base_kind(row.kind) == "producer"
                     for name in row.current_and_former_names)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--sessions", action="store_true", help="find showrunner and unit names")
    sessions = cast(bool, parser.parse_args(argv).sessions)
    record = staff.snapshot()
    names = session_names(record) if sessions else producer_names(record)
    kind = "a showrunner or unit" if sessions else "a producer"
    paths = [path for path in tracked_files(ROOT) if not sessions or path.name not in RECORD_COPIES]
    code = name_hits(ROOT, code_paths(ROOT, paths), names)
    config = name_hits(ROOT, filter(is_config_path, paths), names)
    for heading, hits in (("code", code), ("config", config)):
        print(f"{heading}: {len(hits)} lines name {kind}")
        for hit in hits:
            print(f"  {hit}")
    return 1 if code or config else 0


if __name__ == "__main__":
    sys.exit(main())
