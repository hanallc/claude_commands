"""The saved state of a profile switch."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.herdr import herdr
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff
from scripts.production.development_roles import is_test_role
from scripts.production.staff import StaffRow


class ProfileSwitchStep(Enum):
    ADMITTED = "admitted"
    FENCED = "fenced"
    STOPPED = "stopped"
    EXPORTED = "exported"
    PANE_RESERVED = "pane reserved"
    DESTINATION_PROVED = "destination proved"
    WORK_CONFIRMED = "work confirmed"
    ROLLBACK_RESERVED = "rollback reserved"
    ROLLED_BACK = "rolled back"


class NoProfileRollbackFence(Enum):
    UNFENCED = "unfenced"


@dataclass(frozen=True)
class ProfileSwitchJournal:
    source: StaffRow
    started: datetime
    step: ProfileSwitchStep = ProfileSwitchStep.ADMITTED
    pane: str = ""
    destination: str = ""
    reason: str = ""
    account_applied: bool = False
    rollback_owner: StaffRow | NoProfileRollbackFence = NoProfileRollbackFence.UNFENCED
    exported: bool | None = False

    @property
    def terminal(self) -> bool:
        return self.step in (ProfileSwitchStep.WORK_CONFIRMED, ProfileSwitchStep.ROLLED_BACK)

    @property
    def needs_preflight(self) -> bool:
        return (self.exported is not None and is_test_role(self.source.name)
                and self.step in (ProfileSwitchStep.ADMITTED, ProfileSwitchStep.FENCED))

    @property
    def needs_export(self) -> bool:
        return (self.exported is False and is_test_role(self.source.name)
                and self.step in (ProfileSwitchStep.STOPPED, ProfileSwitchStep.PANE_RESERVED, ProfileSwitchStep.DESTINATION_PROVED))

    @classmethod
    def read(cls, path: Path, source: StaffRow) -> ProfileSwitchJournal:
        try:
            fields = herdr.json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))), "profile switch")
        except FileNotFoundError:
            return cls(source, datetime.now(timezone.utc))
        raw = herdr.json_object(fields.get("source"), "profile switch source")
        saved = staff.StaffRow.from_json(raw)
        if saved.id != source.id or saved.name != source.name or not is_test_role(saved.name):
            raise ValueError("the profile switch source changed")
        rollback_owner = (staff.StaffRow.from_json(fields["rollback_owner"]) if "rollback_owner" in fields
                          else NoProfileRollbackFence.UNFENCED)
        # Main journals omit the export field.
        exported = fields["exported"] is True if "exported" in fields else None
        return cls(saved, datetime.fromisoformat(herdr.json_text(fields.get("started"), "profile switch start")),
                   ProfileSwitchStep(fields.get("step")), herdr.json_text(fields.get("pane"), "profile switch pane"),
                   herdr.json_text(fields.get("destination"), "profile switch destination"),
                   herdr.json_text(fields.get("reason", ""), "profile switch reason"), fields.get("account_applied") is True,
                   rollback_owner, exported)

    def save(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        record: dict[str, object] = {"source": self.source.to_json(), "started": self.started.isoformat(), "step": self.step.value,
                  "pane": self.pane, "destination": self.destination, "reason": self.reason, "account_applied": self.account_applied}
        if isinstance(self.rollback_owner, staff.StaffRow):
            record["rollback_owner"] = self.rollback_owner.to_json()
        if self.exported is not None:
            record["exported"] = self.exported
        write_text_atomic(path, json.dumps(record, sort_keys=True), new_file_mode=0o600)
