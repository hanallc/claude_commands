"""Resolve a conversation's session labels from its current staff owner."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from scripts.production import development_roles, staff
from scripts.lib import legacy_identity


@dataclass(frozen=True)
class StaffLabels:
    record: staff.StaffSnapshot

    @classmethod
    def read(cls) -> StaffLabels:
        return cls.for_record(staff.snapshot())

    @classmethod
    def for_record(cls, record: staff.StaffSnapshot) -> StaffLabels:
        """Join session labels against the report's single staff snapshot."""
        return cls(record)

    def environment(self, environment: Mapping[str, str], session_id: str) -> dict[str, str]:
        """Join the current native runtime identity without inferring a member."""
        result = legacy_identity.without_legacy_identity(environment)
        row = self.record.by_current_session(session_id) if session_id else None
        if row is None:
            return result
        if not development_roles.is_test_role(row.name):
            result["CLAUDE_CODE_SESSION_ID"] = row.current_session
            return result
        match staff.resolve_owner(self.record, row.id):
            case staff.StaffOwner(family=family):
                key = "CODEX_THREAD_ID" if family == "codex" else "CLAUDE_CODE_SESSION_ID"
                other = "CLAUDE_CODE_SESSION_ID" if family == "codex" else "CODEX_THREAD_ID"
                _ = result.pop(other, None)
                result[key] = row.current_session
            case staff.LegacyOwner():
                result["CLAUDE_CODE_SESSION_ID"] = row.current_session
            case staff.OwnerFenced() | staff.OwnerStopped() | staff.OwnerUnproved():
                _ = result.pop("CLAUDE_CODE_SESSION_ID", None)
                _ = result.pop("CODEX_THREAD_ID", None)
        return result
