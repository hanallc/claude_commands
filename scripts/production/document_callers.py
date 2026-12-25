"""Name the caller of a document job that has no staff row, and the address that a job saves."""
from __future__ import annotations

from dataclasses import dataclass
from typing import override

from scripts.agents.staff_record import Kind, NativeFamily, StaffId
from scripts.message.address import CODEX_PREFIX, SESSION_PREFIX


@dataclass(frozen=True)
class SessionAddress:
    """The message address of a native session."""

    family: NativeFamily
    native_id: str

    @override
    def __str__(self) -> str:
        return f"{CODEX_PREFIX if self.family == 'codex' else SESSION_PREFIX}{self.native_id}"

    @classmethod
    def read(cls, value: str) -> SessionAddress:
        for family, prefix in _PREFIXES:
            if value.startswith(prefix) and value != prefix:
                return cls(family, value.removeprefix(prefix))
        raise ValueError("invalid document job caller address")


_PREFIXES: tuple[tuple[NativeFamily, str], ...] = (("claude", SESSION_PREFIX), ("codex", CODEX_PREFIX))


@dataclass(frozen=True)
class StaffCaller:
    """The staff row of the caller gives its address."""


@dataclass(frozen=True)
class SessionCaller:
    """A native session that starts a document job without the staff row of a parent."""

    address: SessionAddress
    kind: Kind = "session"

    @property
    def id(self) -> StaffId:
        return StaffId(self.address.native_id)
