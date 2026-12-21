"""Read the shown words of the List by section and key."""
from __future__ import annotations

import configparser
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from types import MappingProxyType
from typing import Literal

from scripts.lib import cancellation, conf, conf_reads

type Section = Literal["states", "marks", "types"]
type Stamp = conf.ConfigurationStamp | conf.UnstampedConfiguration
_REQUIRED: Mapping[Section, tuple[str, ...]] = {
    "states": ("new", "queued", "working", "answered", "scheduled", "delivered", "closed"),
    "marks": ("needs_me", "new_answer", "blocked", "paused"),
    "types": ("bug", "enhancement", "feature", "investigation", "proposal", "question", "task"),
}
_lock = Lock()


@dataclass(frozen=True)
class Definition:
    _words: Mapping[tuple[Section, str], str]

    def shown(self, section: Section, key: str) -> str:
        return self._words[section, key]


def parse(text: str) -> Definition:
    parser = configparser.ConfigParser(delimiters=("=",), comment_prefixes=("#",), interpolation=None)
    parser.read_string(text)
    if parser.defaults():
        raise ValueError("Each word needs its own section")
    words: dict[tuple[Section, str], str] = {}
    with cancellation.deferred_stops():
        for section, required in _REQUIRED.items():
            cancellation.check()
            seen: set[str] = set()
            for field, word in parser.items(section):
                cancellation.check()
                if not field.endswith(".shown"):
                    continue
                if not word or len(word.splitlines()) != 1:
                    raise ValueError(f"[{section}] {field} needs a word on one line")
                if word in seen:
                    raise ValueError(f"[{section}] repeats the word {word!r}")
                seen.add(word)
                words[section, field.removesuffix(".shown")] = word
            for key in required:
                cancellation.check()
                if (section, key) not in words:
                    raise ValueError(f"[{section}] needs {key}.shown")
    return Definition(MappingProxyType(words))


@lru_cache(maxsize=16)
def _file(path: Path, _stamp: Stamp) -> Definition:
    data = conf.read_bytes(path).data
    conf_reads.record_input("workflow", path, data)
    return parse(data.decode())


@lru_cache(maxsize=16)
def _read(path: Path, stamp: Stamp, repository: Path, backup_stamp: Stamp) -> Definition:
    try:
        return _file(path, stamp)
    except (OSError, ValueError, configparser.Error) as error:
        print(f"warning: {path}: {error}. Use the committed workflow.conf.", file=sys.stderr)
    if path != repository:
        try:
            return _file(repository, backup_stamp)
        except (OSError, ValueError, configparser.Error):
            pass
    # The live file can be the file in the checkout.
    conf_reads.unresolved_input(recovery=True)
    data = subprocess.check_output(["git", "-C", str(repository.parent.parent), "show", "HEAD:config/workflow.conf"])
    return parse(data.decode())


def read() -> Definition:
    """Keep one definition for all readers until the file changes."""
    path = conf.path("workflow")
    repository = conf.repository_root() / "config/workflow.conf"
    with _lock:
        return _read(path, conf.file_stamp(path), repository, conf.file_stamp(repository))
