"""Record config reads in one private log for a test module."""
from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping
import json
import os
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
import re
from threading import local
from typing import Literal, NamedTuple, cast, final, override

_open = os.open
_write = os.write
_close = os.close

CONF_READ_LOG = "CONF_READ_LOG"
CONF_SHIFT_READ_LOG = "CONF_SHIFT_READ_LOG"
CONF_INPUT_SCOPE = "CONF_INPUT_SCOPE"
RECOVERY_REPOSITORY_FALLBACK_ENV = "CLAUDE_CONFIG_RECOVERY_REPOSITORY_FALLBACK"
INPUT_PREFIX = "@input "
SHIFT_MARK = "# test config shift: "
_shift_read_log = os.environ.get(CONF_SHIFT_READ_LOG, "")
# The log that ModuleReadLog sets for this process. None reads CONF_READ_LOG at each record,
# because verify_helper.py runs many commands in one process.
_read_log: str | None = None


class _ThreadReadRecording(local):
    def __init__(self) -> None:
        self.excluded: bool = False


_thread_recording = _ThreadReadRecording()


@contextmanager
def without_recording() -> Generator[None]:
    """Exclude config reads in the current thread for this call."""
    previous = _thread_recording.excluded
    _thread_recording.excluded = True
    try:
        yield
    finally:
        _thread_recording.excluded = previous


def _destination() -> str:
    log = os.environ.get(CONF_READ_LOG, "") if _read_log is None else _read_log
    return "" if _thread_recording.excluded else log


def _append(log: str, text: str) -> None:
    descriptor = _open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        _ = _write(descriptor, (text + "\n").encode("utf-8"))
    finally:
        _close(descriptor)


def record(stem: str, *, deferred: bool = False) -> None:
    if log := _destination():
        if os.environ.get(CONF_INPUT_SCOPE):
            if any(char in stem for char in ("\0", "\r", "\n")):
                _append(log, "@unknown")
                return
            if not deferred:
                _append(log, stem + "\n@unknown")
                return
        _append(log, stem)


class ConfigLookupPolicy(NamedTuple):
    directory_set: bool
    repository_fallback: bool


def lookup_policy() -> ConfigLookupPolicy:
    override = "CONF_DIR" in os.environ
    return ConfigLookupPolicy(override, not override or os.environ.get(RECOVERY_REPOSITORY_FALLBACK_ENV) == "1")


class ConfigInput(NamedTuple):
    """Identify the source and bytes of one config read."""

    stem: str
    location: Literal["live", "repository"]
    path: str
    digest: str
    policy: ConfigLookupPolicy


def parse_input(row: str) -> ConfigInput:
    value = cast(object, json.loads(row.removeprefix(INPUT_PREFIX)))
    if not isinstance(value, list) or len(cast(list[object], value)) != 5:
        raise ValueError("Invalid config input record")
    stem, location, path, digest, policy = cast(list[object], value)
    if (not isinstance(stem, str) or not isinstance(path, str) or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None or location not in ("live", "repository")
            or not isinstance(policy, list) or len(cast(list[object], policy)) != 2):
        raise ValueError("Invalid config input record")
    override, fallback = cast(list[object], policy)
    if not isinstance(override, bool) or not isinstance(fallback, bool):
        raise ValueError("Invalid config lookup policy")
    kind = "live" if location == "live" else "repository"
    return ConfigInput(stem, kind, path, digest, ConfigLookupPolicy(override, fallback))


class ConfigInputScope(NamedTuple):
    repository: Path
    live: Path


@lru_cache(maxsize=8)
def _input_scope(text: str) -> ConfigInputScope | None:
    try:
        value = cast(object, json.loads(text))
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, list) or len(cast(list[object], value)) != 2:
        return None
    repository, live = cast(list[object], value)
    if not isinstance(repository, str) or not isinstance(live, str):
        return None
    scope = ConfigInputScope(Path(repository), Path(live))
    return scope if scope.repository.is_absolute() and scope.live.is_absolute() else None


def input_enabled() -> bool:
    return bool(os.environ.get(CONF_INPUT_SCOPE) and _destination())


def unresolved_input(*, recovery: bool = False) -> None:
    if os.environ.get(CONF_INPUT_SCOPE) and (log := _destination()):
        _append(log, "@recovery" if recovery else "@unknown")


def record_input(stem: str, source: Path, data: bytes) -> None:
    from hashlib import sha256

    log = _destination()
    scope_text = os.environ.get(CONF_INPUT_SCOPE)
    if not log or not scope_text:
        return
    scope = _input_scope(scope_text)
    if scope is None:
        _append(log, "@unknown")
        return
    absolute = source.absolute()
    if absolute == scope.live / f"{stem}.conf":
        location, path = "live", absolute.name
    elif absolute.is_relative_to(scope.repository):
        location, path = "repository", absolute.relative_to(scope.repository).as_posix()
    else:
        _append(log, "@unknown")
        return
    _append(log, INPUT_PREFIX + json.dumps(ConfigInput(stem, location, path, sha256(data).hexdigest(), lookup_policy())))


def shifted_original(mark: str, value: str) -> str:
    if not mark.startswith(SHIFT_MARK):
        return ""
    original, _, shifted = mark.removeprefix(SHIFT_MARK).partition(" ")
    return original if shifted == value else ""


def set_shift_read_log(destination: str) -> str:
    """Select the log in this process and in its child processes."""
    global _shift_read_log
    previous, _shift_read_log = _shift_read_log, destination
    if destination:
        os.environ[CONF_SHIFT_READ_LOG] = destination
    else:
        _ = os.environ.pop(CONF_SHIFT_READ_LOG, None)
    return previous


def record_shift(filename: str, key: str, original: str, shifted: str) -> None:
    destination = _shift_read_log
    if not destination or _thread_recording.excluded:
        return
    try:
        descriptor = _open(destination, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            _ = _write(descriptor, f"{filename}:{key}: {original} -> {shifted}\n".encode())
        finally:
            _close(descriptor)
    except OSError:
        pass


# NamedTuple, not a dataclass: each registry read starts this module, and dataclasses costs about 10 ms.
class ShiftedValue(NamedTuple):
    """A marker links the current value to its committed value."""

    key: str
    original: str
    value: str
    line: int


@lru_cache(maxsize=256)
def shifted_values(contents: str) -> tuple[ShiftedValue, ...]:
    """Find marked settings whose current value agrees with the marker; traced reads repeat the same texts."""
    if SHIFT_MARK not in contents:
        return ()
    shifts: list[ShiftedValue] = []
    previous = before_limit = ""
    for index, line in enumerate(contents.splitlines()):
        if previous.startswith(("# whole:", "# range:")) and before_limit.startswith(SHIFT_MARK):
            key, separator, value = line.partition("=")
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            if separator and (original := shifted_original(before_limit, value)):
                shifts.append(ShiftedValue(key.strip(), original, value, index))
        before_limit, previous = previous, line.strip()
    return tuple(shifts)


def shift_reads_enabled() -> bool:
    return bool(_shift_read_log)


def shift_child_environment() -> dict[str, str]:
    """Preserve the active shift log when a child gets a private environment."""
    environment = {CONF_SHIFT_READ_LOG: _shift_read_log} if _shift_read_log else {}
    if (scope := os.environ.get(CONF_INPUT_SCOPE)) and (log := _destination()):
        environment.update({CONF_INPUT_SCOPE: scope, CONF_READ_LOG: log})
    return environment


class ShiftedConfigKey(NamedTuple):
    """The marked value and the filename that supplied it."""

    filename: str
    shift: ShiftedValue

    def record(self) -> None:
        record_shift(self.filename, self.shift.key, self.shift.original, self.shift.value)


@final
class ShiftTracedValues(Mapping[str, str]):
    """Record raw config values when a caller uses a marked key."""

    def __init__(self, values: Mapping[str, str], shifts: Mapping[str, ShiftedConfigKey]) -> None:
        self._values = values
        self._shifts = shifts

    @override
    def __getitem__(self, key: str) -> str:
        value = self._values[key]
        if (origin := self._shifts.get(key)) is not None and origin.shift.value == value.strip():
            origin.record()
        return value

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    @override
    def __len__(self) -> int:
        return len(self._values)


def shift_origins(path: os.PathLike[str], contents: str) -> dict[str, ShiftedConfigKey]:
    """Find the source and committed value for each marked key."""
    if not shift_reads_enabled():
        return {}
    name = os.path.basename(path)
    return {shift.key: ShiftedConfigKey(name, shift) for shift in shifted_values(contents)}


def trace_values(path: os.PathLike[str], contents: str, values: Mapping[str, str]) -> Mapping[str, str]:
    """Attach read logging to a raw config dictionary during a test."""
    shifts = shift_origins(path, contents)
    return ShiftTracedValues(values, shifts) if shifts else values


def read_text(path: str | os.PathLike[str]) -> str:
    """Read config text and record its input when enabled."""
    stem = os.path.basename(path).removesuffix(".conf")
    record(stem, deferred=True)
    if input_enabled():
        try:
            source = Path(path)
            data = source.read_bytes()
            text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeError):
            unresolved_input()
            raise
        record_input(stem, source, data)
        return text
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class ModuleReadLog:
    """Set the read log for one module and its child processes."""

    def __init__(self, destination: str | os.PathLike[str], input_scope: ConfigInputScope | None = None) -> None:
        self.destination: str = os.fspath(destination)
        self.previous_log: str | None = None
        self.previous_environment: str | None = None
        self.input_scope: ConfigInputScope | None = input_scope
        self.previous_scope: str | None = None

    def __enter__(self) -> None:
        global _read_log
        self.previous_log = _read_log
        self.previous_environment = os.environ.get(CONF_READ_LOG)
        _read_log = self.destination
        os.environ[CONF_READ_LOG] = _read_log
        if self.input_scope is not None:
            self.previous_scope = os.environ.get(CONF_INPUT_SCOPE)
            os.environ[CONF_INPUT_SCOPE] = json.dumps([str(self.input_scope.repository), str(self.input_scope.live)])

    def __exit__(self, *_exception: object) -> None:
        global _read_log
        _read_log = self.previous_log
        if self.previous_environment:
            os.environ[CONF_READ_LOG] = self.previous_environment
        else:
            _ = os.environ.pop(CONF_READ_LOG, None)
        if self.input_scope is not None:
            if self.previous_scope is None:
                _ = os.environ.pop(CONF_INPUT_SCOPE, None)
            else:
                os.environ[CONF_INPUT_SCOPE] = self.previous_scope


def record_reads(destination: str | os.PathLike[str], input_scope: ConfigInputScope | None = None) -> ModuleReadLog:
    return ModuleReadLog(destination, input_scope)
