"""Change `os.environ` for a test and write only the keys that differ."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
import os


@contextmanager
def patched_environment(values: Mapping[str, str]) -> Generator[None]:
    """Set `values` in `os.environ`; on exit make `os.environ` equal its value at entry.

    The result is the same as `mock.patch.dict(os.environ, values)`. That patch clears
    the environment on exit and sets each key again; this one writes only the keys that differ.
    """
    caller = dict(os.environ)
    try:
        _replace_environment(caller, {**caller, **values})
        yield
    finally:
        _replace_environment(dict(os.environ), caller)


@contextmanager
def exact_environment(environment: Mapping[str, str]) -> Generator[None]:
    """Make `os.environ` equal `environment`; restore the caller's values on exit.

    `patch.dict(clear=True)` removes one key at a time and copies the key list for each
    removal. This swap reads `os.environ` once and changes only the keys that differ.
    """
    caller = dict(os.environ)
    try:
        _replace_environment(caller, dict(environment))
        yield
    finally:
        _replace_environment(dict(os.environ), caller)


def _replace_environment(current: dict[str, str], values: dict[str, str]) -> None:
    for key in current.keys() - values.keys():
        del os.environ[key]
    for key, value in values.items():
        if current.get(key) != value:
            os.environ[key] = value
