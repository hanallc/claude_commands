"""Read named wait limits from waits.conf."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import dropwhile
import os
from pathlib import Path
import shlex
import sys
from typing import NoReturn

from scripts.lib import conf


class WaitKind(StrEnum):
    LOCK = "lock.seconds"
    NETWORK_CALL = "network_call.seconds"
    STOP_GRACE = "stop_grace.seconds"
    STALL_ALERT = "stall_alert.minutes"


class WaitSize(StrEnum):
    FAST = "size.fast.seconds"
    SHORT = "size.short.seconds"
    STANDARD = "size.standard.seconds"
    MEDIUM = "size.medium.seconds"
    LONG = "size.long.seconds"
    EXTENDED = "size.extended.seconds"
    MAXIMUM = "size.maximum.seconds"


class OwnWait(StrEnum):
    STEVIE_POOL = "stevie_pool.seconds"


type WaitKey = WaitKind | WaitSize | OwnWait


@dataclass(frozen=True)
class WaitLimit:
    key: WaitKey
    seconds: float

    def limit_message(self, operation: str) -> str:
        return f"Waited {self.seconds:g} seconds for {operation} (waits.conf {self.key})."


WAIT_MEMORY_LIMIT_KEY = "wait_memory_limit_kb"
WAIT_SHELL = Path(__file__).with_name("wait.sh")
# The finish command of wait.sh gets these: what it resumes, and how the wait ended.
WAIT_RESUME_ENV = "WAIT_RESUME"
WAIT_END_ENV = "WAIT_END"


def exec_wait(arguments: Sequence[str], finish: Sequence[str], environment: Mapping[str, str]) -> NoReturn:
    """Replace this process with wait.sh. At the end of the wait, wait.sh replaces itself with finish."""
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    os.execvpe("bash", ["bash", str(WAIT_SHELL), *arguments, "--finish", shlex.join(finish)], dict(environment))


def finish_command(arguments: Sequence[str]) -> Sequence[str]:
    """The command that a wait.sh process runs at the end of its wait, without its env assignments.

    Return no words when the arguments name no readable finish command.
    """
    try:
        words = shlex.split(arguments[arguments.index("--finish") + 1])
    except (ValueError, IndexError):
        return ()
    if words[:1] == ["env"]:
        return tuple(dropwhile(lambda word: "=" in word, words[1:]))
    return tuple(words)


def stop_status(end: str) -> int | None:
    """The exit status for a WAIT_END that names a stop, or None when the wait ended by itself."""
    kind, _, name = end.partition(" ")
    return {"HUP": 129, "INT": 130, "TERM": 143}.get(name) if kind == "stopped" else None


def wait_memory_limit_kb() -> int:
    """Read the most memory in kB of one wait process, Pss plus swap."""
    return conf.read_or_repository("waits").whole(WAIT_MEMORY_LIMIT_KEY)


def read(key: WaitKey) -> WaitLimit:
    """Read a wait in seconds. Raise conf.Unusable when the key has no usable value."""
    settings = conf.read_or_repository("waits")
    if isinstance(key, OwnWait):
        seconds = settings.number(key)
    else:
        seconds = settings.value(key, conf.positive_whole_seconds)
    if key is WaitKind.STALL_ALERT:
        seconds *= 60
    return WaitLimit(key, seconds)
