#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Read live configuration, complete missing default values, and recover invalid values from Git."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache
from importlib import import_module
import json
import math
import os
from pathlib import Path
import re
import sys
from threading import Lock, RLock
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol, TypeVar, cast

from scripts.lib import conf_reads
from scripts.lib.conf_reads import RECOVERY_REPOSITORY_FALLBACK_ENV as RECOVERY_REPOSITORY_FALLBACK_ENV


if TYPE_CHECKING:
    from decimal import Decimal
    from subprocess import CompletedProcess


_LIMIT_PREFIXES = ("# whole:", "# range:", "# one of:", "# agent:")
_CONF_WHITESPACE = " \t\n\v\f\r"
RECOVERY_COMMITS_ENV = "CLAUDE_CONFIG_RECOVERY_COMMITS"
_SETTING_KEY_RENAMES = {
    "accounts": {
        "next_move_percent": "move.next_percent",
        "rate.restart_report_delay_minutes": "rate.restart_usage_report_delay_minutes",
    },
    "aws_target": {
        "refresh_interval_s": "account_refresh_interval_seconds",
        "refresh_timeout_s": "account_refresh_timeout_seconds",
    },
}


_warning_sink: ContextVar[Callable[[str, bool], None] | None] = ContextVar("configuration_warning_sink", default=None)
_defer_path_record: ContextVar[bool] = ContextVar("defer_config_path_record", default=False)


def _print_warning(message: str) -> None:
    print(message, file=sys.stderr)


def _warning(message: str, *, report: bool = True) -> None:
    sink = _warning_sink.get()
    if sink is not None:
        sink(message, report)
    elif report:
        _print_warning(message)


@contextmanager
def diagnostics(*, report: bool = True) -> Generator[list[str]]:
    """Collect reader warnings for a reply, with optional local output."""
    messages: list[str] = []

    def collect(message: str, new_warning: bool) -> None:
        messages.append(message)
        if report and new_warning:
            _print_warning(message)

    token = _warning_sink.set(collect)
    try:
        yield messages
    finally:
        _warning_sink.reset(token)


@dataclass(frozen=True)
class ConfigurationStamp:
    """Identify the file and its modification when the reader opens it."""

    device: int
    inode: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> ConfigurationStamp:
        return cls(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


class UnstampedConfiguration(Enum):
    UNSTAMPED = "no file stamp"


def file_stamp(source: Path) -> ConfigurationStamp | UnstampedConfiguration:
    """Stamp the file without a read, so a cache keyed by the stamp sees each edit."""
    try:
        return ConfigurationStamp.from_stat(source.stat())
    except OSError:
        return UnstampedConfiguration.UNSTAMPED


_report_changes: ContextVar[bool] = ContextVar("report_configuration_changes", default=False)
_reported_bad_edits: set[tuple[Path, str, str, ConfigurationStamp | UnstampedConfiguration]] = set()
_bad_edits_lock = Lock()


@contextmanager
def report_key_changes() -> Generator[None]:
    """Report each change to an invalid live key once."""
    token = _report_changes.set(True)
    try:
        yield
    finally:
        _report_changes.reset(token)


_one_read: ContextVar[dict[tuple[str | Path, Path, bool], ConfigRead] | None] = ContextVar("one_read_per_file", default=None)
# Threads that copy the scope share its reads.
_one_read_lock = RLock()


@contextmanager
def one_read_per_file() -> Generator[None]:
    """Read each live file once in the scope. An edit in the scope applies to the next scope."""
    token = _one_read.set({})
    try:
        yield
    finally:
        _one_read.reset(token)


def _key_warning(source: Path, key: str, reason: str, bad: str,
                 stamp: ConfigurationStamp | UnstampedConfiguration) -> None:
    report = True
    if _report_changes.get():
        identity = (source, key, bad, stamp)
        with _bad_edits_lock:
            report = identity not in _reported_bad_edits
            _reported_bad_edits.add(identity)
    _warning(f"warning: {reason}", report=report)


class InvalidKey(Exception):
    """The requested configuration key contains an uppercase letter."""


def _require_lower_case(key: str) -> None:
    if key != key.lower():
        raise InvalidKey(f"configuration key {key!r} must be lower case")


class Unusable(ValueError):
    """The named configuration key has no usable value."""


@dataclass(frozen=True)
class Setting:
    """The setting holds its stored value, limit, and source line."""
    value: str
    limit: str
    line: int


@dataclass(frozen=True)
class _ShiftedSetting(Setting):
    """A test fixture setting carries its committed value."""

    origin: conf_reads.ShiftedConfigKey


Result = TypeVar("Result")


@dataclass(frozen=True)
class UsableLiveValue[Value]:
    """The live configuration supplies this usable value."""
    value: Value


@dataclass(frozen=True)
class RecoveredValue[Value]:
    """The recovered configuration value includes the reason for recovery."""
    value: Value
    reason: str


@dataclass(frozen=True)
class UnavailableValue:
    """The reason explains why no usable configuration value is available."""
    reason: str


class _MissingKey(ValueError):
    """The file has no effective entry for the requested key."""


@dataclass(frozen=True)
class _UnreadableFile:
    """The file read failure holds its reason and whether the file is missing."""
    reason: str
    missing: bool


class UseConfiguredValue(Enum):
    """Read current configuration when the call starts."""

    CURRENT = "current configuration"


class HostOverride(Enum):
    """Tell whether a `<key>.<host>` key for the reading host replaces the key.

    IGNORED fits a key whose last part names something other than the reading host, such as a watched machine.
    """

    APPLIES = "the reading host key replaces the key"
    IGNORED = "the key is read as written"


@dataclass(frozen=True)
class ConfigRead:
    """Keep one live file read for the settings used in one pass."""

    file: str | Path
    source: Path
    settings: dict[str, Setting] | _UnreadableFile
    repository_allowed: bool
    stamp: ConfigurationStamp | UnstampedConfiguration = UnstampedConfiguration.UNSTAMPED

    def _resolve(self, key: str, convert: Callable[[str], Result], *, warn: bool,
                 default: Result | UseConfiguredValue = UseConfiguredValue.CURRENT, allow_blank: bool = False,
                 recover_invalid: bool = True, use_file_limits: bool = True,
                 host_override: HostOverride = HostOverride.APPLIES
                 ) -> UsableLiveValue[Result] | RecoveredValue[Result] | UnavailableValue:
        def read_value(selected_key: str, setting: Setting) -> Result:
            if not use_file_limits:
                return convert(setting.value)
            if allow_blank and not setting.value and not setting.limit.startswith(_LIMIT_PREFIXES):
                return convert("")
            return _converted(setting, convert, self.source, key, require_whole_limit=selected_key == key)

        return self._resolve_setting(key, read_value, warn=warn, default=default, recover_invalid=recover_invalid,
                                     use_file_limits=use_file_limits, host_override=host_override)

    def _resolve_setting(self, key: str, convert: Callable[[str, Setting], Result], *, warn: bool,
                         default: Result | UseConfiguredValue = UseConfiguredValue.CURRENT,
                         recover_invalid: bool = True, use_file_limits: bool = True,
                         host_override: HostOverride
                         ) -> UsableLiveValue[Result] | RecoveredValue[Result] | UnavailableValue:
        _require_lower_case(key)
        bad = "<missing>"

        def read_key(settings: dict[str, Setting]) -> tuple[Result, str | None]:
            nonlocal bad
            selected_key = (_effective_key(settings, key, local_host_key_name())
                            if host_override is HostOverride.APPLIES else key)
            try:
                setting = _setting(settings, selected_key, HostOverride.IGNORED)
            except _MissingKey:
                if isinstance(default, UseConfiguredValue):
                    raise
                return default, None
            if isinstance(setting, _ShiftedSetting):
                setting.origin.record()
            bad = setting.value
            return convert(selected_key, setting), setting.value

        repository_allowed = False
        try:
            if isinstance(self.settings, _UnreadableFile):
                repository_allowed = self.settings.missing
                raise ValueError(self.settings.reason)
            value, _ = read_key(self.settings)
            return UsableLiveValue(value)
        except (OSError, UnicodeError, ValueError, ArithmeticError) as error:
            repository_allowed = repository_allowed or isinstance(error, _MissingKey)
            reason = f"{self.source}: {key}={bad!r}: {error}"
        if not recover_invalid and not repository_allowed:
            return UnavailableValue(reason)
        if repository_allowed and self.repository_allowed and isinstance(self.file, str):
            repository = _repository_path(self.file)
            if repository != self.source:
                try:
                    settings, _ = _read_repository(self.file, repository)
                    value, _ = read_key(settings)
                    conf_reads.unresolved_input(recovery=True)
                    return RecoveredValue(value, reason)
                except _MissingKey as error:
                    if conf_reads.shift_reads_enabled():
                        reason = f"{repository}: {key}='<missing>': {error}"
                except (OSError, UnicodeError, ValueError, ArithmeticError):
                    pass
        if warn:
            _key_warning(self.source, key, reason, bad, self.stamp)
        current_limit = ""
        if use_file_limits and isinstance(self.settings, dict):
            current = self.settings.get(self.effective_key(key) if host_override is HostOverride.APPLIES else key)
            if current is not None and current.limit.startswith(_LIMIT_PREFIXES):
                current_limit = current.limit
        fallback: RecoveredValue[Result] | None = None
        for settings in _committed_settings(self.source):
            try:
                value, raw_value = read_key(settings)
            except (ValueError, ArithmeticError):
                continue
            if not current_limit:
                return RecoveredValue(value, reason)
            # A recovered agent must pass the current catalog check.
            if fallback is None and not current_limit.startswith("# agent:"):
                fallback = RecoveredValue(value, reason)
            if raw_value is None:
                continue
            try:
                _limits(current_limit, raw_value, self.source, key)
            except (ValueError, ArithmeticError):
                continue
            return RecoveredValue(value, reason)
        return fallback if fallback is not None else UnavailableValue(reason)

    def origin(self, key: str, convert: Callable[[str], Result], *, use_file_limits: bool = True
               ) -> UsableLiveValue[Result] | RecoveredValue[Result] | UnavailableValue:
        """Read a live or recovered value. The converter can supply all validation."""
        return self._resolve(key, convert, warn=False, use_file_limits=use_file_limits)

    def value(self, key: str, convert: Callable[[str], Result], *,
              default: Result | UseConfiguredValue = UseConfiguredValue.CURRENT, allow_blank: bool = False,
              recover_invalid: bool = True, host_override: HostOverride = HostOverride.APPLIES) -> Result:
        """Read one key with a domain conversion and an optional default."""
        result = self._resolve(key, convert, warn=True, default=default, allow_blank=allow_blank,
                               recover_invalid=recover_invalid, host_override=host_override)
        if isinstance(result, UnavailableValue):
            raise Unusable(f"{result.reason}; no usable committed value" if recover_invalid else result.reason)
        return result.value

    def text(self, key: str, *, recover_invalid: bool = True) -> str:
        """Read text and allow defaults for missing values."""
        return self.value(key, str, recover_invalid=recover_invalid)

    def effective_key(self, key: str) -> str:
        """Return the host override key when the live file has one."""
        _require_lower_case(key)
        if isinstance(self.settings, dict):
            return _effective_key(self.settings, key, local_host_key_name())
        return key

    def number(self, key: str) -> float:
        return self.value(key, _number)

    def whole(self, key: str) -> int:
        return self.value(key, _whole)

    def whole_upper_bound(self, key: str) -> int:
        """Read the effective upper bound. Use the machine value if its limit has no upper bound."""
        def read_bound(selected_key: str, setting: Setting) -> int:
            limit = setting.limit
            if not limit.startswith("# whole:"):
                if selected_key != key:
                    return _whole(setting.value)
                raise ValueError("expected a # whole: limit")
            low, high = _range_bounds(limit, "# whole:")
            if not high:
                if selected_key != key:
                    return _converted(setting, _whole, self.source, selected_key)
                raise ValueError("expected an upper bound")
            upper = _whole(high)
            if low and upper < _whole(low):
                raise ValueError(f"invalid limit {limit}")
            return upper

        result = self._resolve_setting(key, read_bound, warn=True, use_file_limits=False,
                                       host_override=HostOverride.APPLIES)
        if isinstance(result, UnavailableValue):
            raise Unusable(f"{result.reason}; no usable whole-number upper bound")
        return result.value

    def words(self, key: str) -> tuple[str, ...]:
        return self.value(key, lambda value: tuple(value.split()))

    def keys(self) -> tuple[str, ...]:
        """Return the key names, from the recovered file when the live file is unreadable. No value is checked."""
        settings = self.settings
        if isinstance(settings, _UnreadableFile):
            settings = self._recover_file(settings)
        return tuple(settings)

    def values(self, *keys: str, host_only_prefix: str = "") -> dict[str, str]:
        """Return all values when no keys are given. Add base keys for host overrides that match the prefix."""
        for key in keys:
            _require_lower_case(key)
        _require_lower_case(host_only_prefix)
        settings = self.settings
        if isinstance(settings, _UnreadableFile):
            settings = self._recover_file(settings)
        selected = dict.fromkeys(keys or settings)
        if host_only_prefix:
            suffix = f".{local_host_key_name()}"
            for key in settings:
                if key.startswith(host_only_prefix) and key.endswith(suffix):
                    selected[key.removesuffix(suffix)] = None
        result: dict[str, str] = {}
        for key in selected:
            try:
                setting = _setting(settings, key)
            except _MissingKey:
                continue
            if isinstance(setting, _ShiftedSetting):
                setting.origin.record()
            if not setting.value and not setting.limit.startswith(_LIMIT_PREFIXES):
                result[key] = setting.value
                continue
            try:
                _limits(setting.limit, setting.value, self.source, key)
                result[key] = setting.value
            except ValueError:
                result[key] = self.text(key)
        return result

    def _recover_file(self, fault: _UnreadableFile) -> dict[str, Setting]:
        if fault.missing and self.repository_allowed and isinstance(self.file, str):
            try:
                repository = _repository_path(self.file)
                settings, _ = _read_repository(self.file, repository)
                conf_reads.unresolved_input(recovery=True)
                return settings.copy()
            except (OSError, UnicodeError):
                pass
        for settings in _committed_settings(self.source):
            _warning(f"warning: {self.source}: keys: {fault.reason}")
            return settings
        _warning(f"warning: {self.source}: keys: {fault.reason}")
        raise Unusable(f"{self.source}: keys: {fault.reason}; no usable committed file")


@dataclass(frozen=True)
class ConfigurationBytes:
    """The file bytes and the stamp of the open file."""

    data: bytes
    stamp: ConfigurationStamp


def _file_stamp(descriptor: int) -> ConfigurationStamp:
    return ConfigurationStamp.from_stat(os.fstat(descriptor))


def read_bytes(source: Path) -> ConfigurationBytes:
    """Read bytes for a pass that also needs a configuration digest."""
    with source.open("rb") as stream:
        # An edit during the read must invalidate the stamp.
        stamp = _file_stamp(stream.fileno())
        return ConfigurationBytes(stream.read(), stamp)


def _read_config_input(stem: str, source: Path) -> ConfigurationBytes:
    snapshot = read_bytes(source)
    conf_reads.record_input(stem, source, snapshot.data)
    return snapshot


def _live_stem(file: str | Path) -> str | Path:
    """Use the stem of an active .conf path for repository recovery."""
    if isinstance(file, Path) and file.suffix == ".conf" and file.expanduser().parent.resolve() == directory().resolve():
        return file.stem
    return file


def read(file: str | Path, *, load: Callable[[Path], ConfigurationBytes] | None = None) -> ConfigRead:
    """Read and parse the live file once; resolve faults when a setting is used."""
    return _read_file(_live_stem(file), _read_path(file), load=load)


def _read_file(file: str | Path, source: Path, *, load: Callable[[Path], ConfigurationBytes] | None = None,
               fixture_stem: str | None = None) -> ConfigRead:
    reads = _one_read.get()
    if reads is None or load is not None or fixture_stem is not None:
        return _read_now(file, source, load=load, fixture_stem=fixture_stem)
    key = (file, source, _report_changes.get())
    with _one_read_lock:
        config = reads.get(key)
        if config is None:
            config = reads[key] = _read_now(file, source)
    return config


def _read_now(file: str | Path, source: Path, *, load: Callable[[Path], ConfigurationBytes] | None = None,
              fixture_stem: str | None = None) -> ConfigRead:
    repository_allowed = not _uses_directory_override()
    stamp: ConfigurationStamp | UnstampedConfiguration = UnstampedConfiguration.UNSTAMPED
    recording = conf_reads.input_enabled()
    try:
        if fixture_stem is not None:
            settings, stamp = _read_repository(fixture_stem, source)
            return ConfigRead(file, source, settings.copy(), repository_allowed, stamp)
        if load is not None or recording:
            if load is not None:
                if recording:
                    conf_reads.unresolved_input()
                snapshot = load(source)
            else:
                stem = file if isinstance(file, str) else file.stem
                snapshot = _read_config_input(stem, source)
            if load is not None or _report_changes.get():
                stamp = snapshot.stamp
            contents = snapshot.data.decode("utf-8")
        elif _report_changes.get():
            with source.open(encoding="utf-8") as stream:
                try:
                    contents = stream.read()
                finally:
                    stamp = _file_stamp(stream.fileno())
        else:
            contents = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        if recording and load is None:
            conf_reads.unresolved_input()
        return ConfigRead(file, source, _UnreadableFile(str(error), isinstance(error, (FileNotFoundError, NotADirectoryError))),
                          repository_allowed, stamp)
    return ConfigRead(file, source, _read_settings(contents, source), repository_allowed, stamp)


def read_or_repository(stem: str, *, missing_keys_from_repository: bool = False) -> ConfigRead:
    """Use the repository file when the fixture has no copy.

    Allow callers to use repository values for missing fixture keys.
    """
    source = _repository_override(stem)
    fixture_stem = stem if isinstance(source, Path) and conf_reads.shift_reads_enabled() else None
    config = _read_file(source, _read_path(source), fixture_stem=fixture_stem)
    return replace(config, repository_allowed=True) if missing_keys_from_repository else config


def _repository_override(stem: str) -> str | Path:
    if _uses_directory_override() and not _read_path(stem).exists():
        return _repository_path(stem)
    return stem


def _uses_directory_override() -> bool:
    # A snapshot can set CONF_DIR and keep the default directory's recovery rules.
    return "CONF_DIR" in os.environ and os.environ.get(RECOVERY_REPOSITORY_FALLBACK_ENV) != "1"


def directory() -> Path:
    """Return the live configuration folder, or the test fixture override."""
    return Path(os.environ.get("CONF_DIR") or "~/.claude/config").expanduser()


def _read_path(file: str | Path) -> Path:
    """Leave the input record to the reader and use the public path resolver."""
    if not conf_reads.input_enabled():
        return path(file)
    token = _defer_path_record.set(True)
    try:
        return path(file)
    finally:
        _defer_path_record.reset(token)


def path(file: str | Path) -> Path:
    conf_reads.record(file if isinstance(file, str) else file.stem, deferred=_defer_path_record.get())
    if isinstance(file, Path):
        return file.expanduser()
    if not file or Path(file).name != file or file.endswith(".conf"):
        raise Unusable(f"{file}: file: expected a configuration stem")
    return directory() / f"{file}.conf"


def repository_root() -> Path:
    """Find live repository data for the selected scripts."""
    code_root = Path(__file__).resolve().parents[2]
    if os.environ.get("VERIFY_SCRIPT_PIN") == str(code_root) and (repository := os.environ.get("VERIFY_SCRIPT_REPO")):
        return Path(repository)
    return code_root


def _repository_path(stem: str) -> Path:
    """Return the repository configuration file for a validated stem."""
    conf_reads.record(stem, deferred=True)
    return repository_root() / "config" / f"{stem}.conf"


# A comment starts with "#" at the start of a line or after white space.
_COMMENT = re.compile(r"(?:^|\s)#", flags=re.ASCII)


def _parse(source: str) -> dict[str, Setting]:
    return dict(_parsed(source))


def current_setting_key(stem: str, key: str) -> str:
    """Return the current key and keep its host suffix."""
    renames = _SETTING_KEY_RENAMES.get(stem)
    if renames is None:
        return key
    for old, current in renames.items():
        if key == old or key.startswith(old + "."):
            return current + key[len(old):]
    return key


class _StoredRow(NamedTuple):
    """One row of a config text; the section is empty above the first section line."""

    section: str
    key: str
    setting: Setting

    @property
    def full_name(self) -> str:
        return f"{self.section}.{self.key}" if self.section else self.key


def may_have_host_override(source: str) -> bool:
    """Treat every dotted setting as a possible override for a different host."""
    return any("." in key for key, _ in _parsed(source))


@lru_cache(maxsize=256)
def _parsed(source: str) -> tuple[tuple[str, Setting], ...]:
    """Parse each config text one time; the service and the tests read the same files again and again."""
    settings: dict[str, Setting] = {}
    for row in _stored_rows(source):
        _ = settings.setdefault(row.key, row.setting)
    return tuple(settings.items())


def _stored_rows(source: str) -> Iterator[_StoredRow]:
    previous = section = ""
    for index, raw in enumerate(source.splitlines()):
        line = (_COMMENT.split(raw, maxsplit=1)[0] if "#" in raw else raw).strip(_CONF_WHITESPACE)
        if line.startswith("["):
            section = line[1:].partition("]")[0].strip(_CONF_WHITESPACE)
        elif line:
            key, separator, value = line.partition("=")
            if separator:
                yield _StoredRow(section, key.strip(_CONF_WHITESPACE),
                                 Setting(value.strip(_CONF_WHITESPACE), previous, index))
        previous = raw.strip(_CONF_WHITESPACE)


def _read_settings(contents: str, source: Path) -> dict[str, Setting]:
    """Read settings with current keys and attach shift marks for test tracing."""
    settings = _parse(contents)
    if conf_reads.shift_reads_enabled():
        for shift in conf_reads.shifted_values(contents):
            setting = settings.get(shift.key)
            if setting is not None and setting.line == shift.line:
                origin = conf_reads.ShiftedConfigKey(source.name, shift)
                settings[shift.key] = _ShiftedSetting(setting.value, setting.limit, setting.line, origin)
    if source.name == "aws_target.conf":
        for key in tuple(settings):
            current = current_setting_key(source.stem, key)
            if current != key:
                _ = settings.setdefault(current, settings.pop(key))
    return settings


_repository_fixtures: dict[tuple[str, Path, ConfigurationStamp], dict[str, Setting]] = {}
_repository_fixtures_lock = Lock()


# Implicit fallbacks use fixture rules in tests. Explicit reads use the stored file.
def _read_repository(stem: str, source: Path) -> tuple[dict[str, Setting], ConfigurationStamp | UnstampedConfiguration]:
    if conf_reads.input_enabled():
        snapshot = _read_config_input(stem, source)
        contents = snapshot.data.decode("utf-8")
        if conf_reads.shift_reads_enabled():
            return _fixture_settings(stem, source, contents), snapshot.stamp
        return _read_settings(contents, source), UnstampedConfiguration.UNSTAMPED
    if not conf_reads.shift_reads_enabled():
        return _read_settings(source.read_text(encoding="utf-8"), source), UnstampedConfiguration.UNSTAMPED
    with source.open(encoding="utf-8") as stream:
        stamp = _file_stamp(stream.fileno())
        key = (stem, source, stamp)
        if (cached := _repository_fixtures.get(key)) is not None:
            return cached, stamp
        contents = stream.read()
    parsed = _fixture_settings(stem, source, contents)
    with _repository_fixtures_lock:
        _repository_fixtures[key] = parsed
        if len(_repository_fixtures) > 128:
            _ = _repository_fixtures.pop(next(iter(_repository_fixtures)))
    return parsed, stamp


def _fixture_settings(stem: str, source: Path, contents: str) -> dict[str, Setting]:
    from scripts.lib import conf_fixture

    lines = conf_fixture.config_lines(f"{stem}.conf", contents, settings=settings, decimal=decimal)
    return _read_settings("\n".join(lines), source)


def settings(source: str) -> dict[str, Setting]:
    """Return each stored key of a config text, with its first value and line."""
    return _parse(source)


def has_sections(source: str) -> bool:
    return any(row.section for row in _stored_rows(source))


def named_settings(source: str) -> dict[str, Setting]:
    """Return each row by the names that select it for a change.

    In a file with sections, `section.key` selects a row. The key alone selects it only when one section has the key.
    """
    if not has_sections(source):
        return settings(source)
    named: dict[str, Setting] = {}
    short: dict[str, list[_StoredRow]] = {}
    for row in _stored_rows(source):
        if row.full_name not in named:
            named[row.full_name] = row.setting
            short.setdefault(row.key, []).append(row)
    for key, rows in short.items():
        if len(rows) == 1:
            _ = named.setdefault(key, rows[0].setting)
    return named


def _full_name(source: str, key: str) -> str:
    """Return `section.key` for a stored row. A key of two or more sections is an error; an unknown key stays as it is."""
    names = list(dict.fromkeys(row.full_name for row in _stored_rows(source) if key in (row.full_name, row.key)))
    if key in names or not names:
        return key
    if len(names) > 1:
        raise ValueError(f"this key is in {len(names)} sections. Use {', '.join(names[:-1])} or {names[-1]}")
    return names[0]


def full_name(file: str | Path, key: str) -> str:
    """Return the one name of a stored row for the live write, the waiting list and the commit."""
    source = path(file)
    try:
        return _full_name(source.read_text(encoding="utf-8"), key)
    except (OSError, UnicodeError, ValueError) as error:
        raise Unusable(f"{source}: {key}: {error}") from error


def _editable_settings(source: Path, key: str) -> dict[str, Setting]:
    contents = source.read_text(encoding="utf-8")
    if not has_sections(contents):
        return _read_settings(contents, source)
    _ = _full_name(contents, key)
    return named_settings(contents)


def host_key_name(host_name: str) -> str:
    """Return the lower-case short host name for configuration keys."""
    return host_name.partition(".")[0].lower()


def local_host_key_name() -> str:
    """Return the local host name for configuration keys."""
    import socket  # Loaded here: most config reads need no host name (L643).

    return host_key_name(socket.gethostname())


def _effective_key(settings: dict[str, Setting], key: str, host: str) -> str:
    candidate = f"{key}.{host}"
    return candidate if candidate in settings else key


def _setting(settings: dict[str, Setting], key: str, host_override: HostOverride = HostOverride.APPLIES) -> Setting:
    try:
        if host_override is HostOverride.IGNORED:
            return settings[key]
        return settings[_effective_key(settings, key, local_host_key_name())]
    except KeyError:
        raise _MissingKey("key is missing") from None


def _range_bounds(limit: str, form: str) -> tuple[str, str]:
    bounds = limit.removeprefix(form).split("..")
    if len(bounds) != 2:
        raise ValueError(f"invalid limit {limit}")
    return bounds[0].strip(_CONF_WHITESPACE), bounds[1].strip(_CONF_WHITESPACE)


def _limits(limit: str, value: str, source: Path, key: str) -> None:
    if limit.startswith("# agent:"):
        _agent_limit(limit.removeprefix("# agent:").strip(_CONF_WHITESPACE), value, source, key)
        return
    if not value.strip(_CONF_WHITESPACE):
        raise ValueError("value is empty")
    if limit.startswith("# one of:"):
        choices = tuple(word.strip(_CONF_WHITESPACE) for word in limit.removeprefix("# one of:").split(","))
        if value not in choices:
            raise ValueError(f"expected one of {', '.join(choices)}")
    elif limit.startswith(("# whole:", "# range:")):
        form = "# whole:" if limit.startswith("# whole:") else "# range:"
        low, high = _range_bounds(limit, form)
        convert = _whole if form == "# whole:" else decimal
        number = convert(value)
        if (low and number < convert(low)) or (high and number > convert(high)):
            raise ValueError(f"outside range {low}..{high}")


class _AgentValueCheck(Protocol):
    def check_agent_value(self, registry: Path, context: str, family: Literal["claude", "codex"],
                          value: str) -> None: ...


def _agent_limit(family: str, value: str, source: Path, key: str) -> None:
    if family not in ("claude", "codex"):
        raise ValueError(f"unknown agent family {family!r}")

    # The registry imports the configuration reader through build_folders.
    models_registry = cast(_AgentValueCheck, cast(object, import_module("scripts.lib.models_registry")))
    registry = path(_repository_override("models"))
    try:
        models_registry.check_agent_value(registry, f"{source.stem}.{key}", family, value)
    except (OSError, UnicodeError) as error:
        raise ValueError(f"cannot check {family} agent value: {error}") from error


def decimal(value: str) -> Decimal:
    from decimal import Decimal, InvalidOperation

    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("expected a finite number") from error
    if not result.is_finite() or not math.isfinite(float(result)):
        raise ValueError("expected a finite number")
    return result


def on_off(value: str) -> bool:
    if value not in ("on", "off"):
        raise ValueError("expected on or off")
    return value == "on"


def _number(value: str) -> float:
    return float(decimal(value))


def _whole(value: str) -> int:
    if not re.fullmatch(r"[+-]?[0-9]+", value):
        raise ValueError("expected a whole number")
    return int(value)


def file_byte_count(value: str) -> int:
    """Check a whole number against the platform limit for a file read."""
    result = _whole(value)
    if result > sys.maxsize:
        raise ValueError(f"exceeds the file byte count limit of {sys.maxsize}")
    return result


def positive_whole(value: str) -> int:
    result = _whole(value)
    if result <= 0:
        raise ValueError("expected a positive whole number")
    return result


def positive_whole_seconds(value: str) -> float:
    return float(positive_whole(value))


def _git(folder: Path, *arguments: str) -> CompletedProcess[str]:
    import subprocess

    try:
        return subprocess.run(["git", "-C", str(folder), *arguments], capture_output=True, text=True, check=False)
    except (OSError, UnicodeError) as error:
        return subprocess.CompletedProcess(["git", *arguments], 1, "", str(error))


def _may_have_history(folder: Path) -> bool:
    if "GIT_DIR" in os.environ:
        return True

    from scripts.lib import git_files

    try:
        try:
            _ = git_files.locate(folder.absolute())
        except git_files.NotACheckout:
            # A bare repository has HEAD but no .git entry. Let Git check its worktree settings.
            start = folder.resolve()
            return any(
                os.path.lexists(parent / "HEAD")
                and (os.path.lexists(parent / "refs") or os.path.lexists(parent / "commondir"))
                for parent in (start, *start.parents)
            )
    except (git_files.GitFilesError, OSError, RuntimeError):
        pass
    return True


def capture_recovery_commits(directories: tuple[Path, ...]) -> dict[str, str]:
    """Read one recovery commit per configuration checkout."""
    commits: dict[str, str] = {}
    for directory in directories:
        if not _may_have_history(directory):
            continue
        root = _git(directory, "rev-parse", "--show-toplevel")
        if root.returncode:
            continue
        checkout = Path(root.stdout.strip())
        key = str(checkout.resolve())
        if key in commits:
            continue
        head = _git(checkout, "rev-parse", "--verify", "HEAD^{commit}")
        if head.returncode == 0:
            commits[key] = head.stdout.strip()
    return commits


def _committed_files(source: Path) -> Iterator[str]:
    if not _may_have_history(source.parent):
        return
    root = _git(source.parent, "rev-parse", "--show-toplevel")
    if root.returncode:
        return
    checkout = Path(root.stdout.strip())
    try:
        relative = source.resolve().relative_to(checkout.resolve()).as_posix()
    except ValueError:
        return
    revisions: tuple[str, ...] = ()
    if recovery := os.environ.get(RECOVERY_COMMITS_ENV):
        commits = cast(dict[str, str], json.loads(recovery))
        if not (commit := commits.get(str(checkout.resolve()))):
            return
        revisions = (commit,)
    history = _git(checkout, "log", "--format=%H", *revisions, "--", relative)
    for revision in history.stdout.splitlines() if history.returncode == 0 else ():
        committed = _git(checkout, "show", f"{revision}:{relative}")
        if committed.returncode == 0:
            yield committed.stdout


def _committed_settings(source: Path) -> Iterator[dict[str, Setting]]:
    conf_reads.unresolved_input(recovery=True)
    stem = source.stem
    use_fixture_rules = (conf_reads.shift_reads_enabled()
                         and source.resolve() == _repository_path(stem).resolve())
    for contents in _committed_files(source):
        if use_fixture_rules:
            yield _fixture_settings(stem, source, contents)
        else:
            yield _read_settings(contents, source)


def _converted(setting: Setting, convert: Callable[[str], Result], source: Path, key: str, *,
               require_whole_limit: bool = True) -> Result:
    whole = convert is _whole or convert is positive_whole or convert is positive_whole_seconds
    if whole and require_whole_limit and not setting.limit.startswith("# whole:"):
        raise ValueError("expected a # whole: limit")
    if convert is _number and not setting.limit.startswith("# range:"):
        raise ValueError("expected a # range: limit")
    result = convert(setting.value)
    _limits(setting.limit, setting.value, source, key)
    return result


def effective_line(file: str | Path, key: str) -> tuple[int, str]:
    """Return the effective source line index and its value without a write."""
    _require_lower_case(key)
    source = path(file)
    try:
        setting = _setting(_read_settings(source.read_text(encoding="utf-8"), source), key)
    except (OSError, UnicodeError, ValueError) as error:
        raise Unusable(f"{source}: {key}: {error}") from error
    return setting.line, setting.value


def known_host_names() -> frozenset[str]:
    """Return the local and configured short host names in lowercase."""
    source = path("machines")
    try:
        machines = _parse(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        machines, _ = _read_repository("machines", _repository_path("machines"))
    aliases = machines.get("aliases")
    hosts = {local_host_key_name()}
    if aliases is not None:
        for alias in aliases.value.split():
            hosts.add(host_key_name(alias))
            names = machines.get(f"{alias}.hosts")
            if names is not None:
                hosts.update(host_key_name(name) for name in names.value.split())
    return frozenset(hosts)


def host_suffix(key: str, names: frozenset[str]) -> str:
    """Return the known host suffix or an empty string."""
    base, _, suffix = key.rpartition(".")
    return suffix if base and suffix.casefold() in names else ""


def full_model_color_key(file: str | Path, key: str) -> bool:
    """Check for a full model ID in a statusline color key."""
    is_statusline = file.name == "statusline.conf" if isinstance(file, Path) else file == "statusline"
    return is_statusline and re.fullmatch(
        r"model\.(?:gpt-[0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)*|claude-[a-z][a-z0-9-]*-[0-9][a-z0-9-]*)", key,
    ) is not None


def host_override(settings: dict[str, Setting], key: str) -> str | None:
    """Find a child key whose suffix names a known host."""
    prefix = f"{key}."
    candidates = [candidate for candidate in settings if candidate.startswith(prefix)]
    if not candidates:
        return None
    names = known_host_names()
    return next((candidate for candidate in candidates if candidate[len(prefix):].casefold() in names), None)


def editable_line(file: str | Path, key: str) -> tuple[int, str]:
    """Return the key's line and value when no host override exists."""
    _require_lower_case(key)
    source = path(file)
    try:
        settings = _editable_settings(source, key)
        if key not in settings:
            raise ValueError("exact stored key is missing")
        setting = settings[key]
        if (candidate := host_override(settings, key)) is not None:
            raise ValueError(
                f"{key} at line {setting.line + 1} has host override "
                + f"{candidate} at line {settings[candidate].line + 1}"
            )
    except (OSError, UnicodeError, ValueError) as error:
        raise Unusable(f"{source}: {key}: {error}") from error
    return setting.line, setting.value


def check(file: str | Path, key: str, value: str) -> None:
    _require_lower_case(key)
    source = path(file)
    try:
        setting = _setting(_editable_settings(source, key), key)
        _limits(setting.limit, value, source, key)
    except (OSError, UnicodeError, ValueError) as error:
        raise Unusable(f"{source}: {key}={value!r}: {error}") from error


def main(arguments: list[str] | None = None) -> int:
    args = sys.argv[1:] if arguments is None else arguments
    if len(args) != 3 or args[0] != "get":
        print("usage: conf.py get FILE KEY", file=sys.stderr)
        return 2
    try:
        _require_lower_case(args[2])
        print(read(args[1]).text(args[2]))
    except (InvalidKey, Unusable) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
