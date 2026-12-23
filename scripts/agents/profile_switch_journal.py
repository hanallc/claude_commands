"""The saved state of a profile switch."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

from scripts.herdr import pane_reader, herdr
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import staff
from scripts.production.development_roles import is_test_kind
from scripts.production.staff import StaffRow


if TYPE_CHECKING:
    from scripts.agents.restart import ProfileSwitchPane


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


class NoSourcePane(Enum):
    UNSAVED = "unsaved"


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
    rollback_pane: str = ""
    version: int = 1
    herdr_session: str = ""
    terminal_id: str = ""
    launch_marker: str = ""
    rollback_herdr_session: str = ""
    rollback_terminal: str = ""
    source_pane: ProfileSwitchPane | NoSourcePane = NoSourcePane.UNSAVED

    @property
    def terminal(self) -> bool:
        return self.step in (ProfileSwitchStep.WORK_CONFIRMED, ProfileSwitchStep.ROLLED_BACK)

    @property
    def needs_preflight(self) -> bool:
        return (self.exported is not None and is_test_kind(self.source.kind)
                and self.step in (ProfileSwitchStep.ADMITTED, ProfileSwitchStep.FENCED))

    @property
    def needs_export(self) -> bool:
        return (self.exported is False and is_test_kind(self.source.kind)
                and self.step in (ProfileSwitchStep.STOPPED, ProfileSwitchStep.PANE_RESERVED, ProfileSwitchStep.DESTINATION_PROVED))

    @classmethod
    def read(cls, path: Path, source: StaffRow) -> ProfileSwitchJournal:
        try:
            fields = pane_reader.json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))), "profile switch")
        except FileNotFoundError:
            return cls(source, datetime.now(timezone.utc))
        raw = pane_reader.json_object(fields.get("source"), "profile switch source")
        saved = staff.StaffRow.from_json(raw)
        if saved.id != source.id or saved.name != source.name or not is_test_kind(saved.kind):
            raise ValueError("the profile switch source changed")
        rollback_owner = (staff.StaffRow.from_json(fields["rollback_owner"]) if "rollback_owner" in fields
                          else NoProfileRollbackFence.UNFENCED)
        # Main journals omit the export field.
        exported = fields["exported"] is True if "exported" in fields else None
        step = ProfileSwitchStep(fields.get("step"))
        pane = pane_reader.json_text(fields.get("pane"), "profile switch pane")
        rollback_pane = pane_reader.json_text(fields.get("rollback_pane", ""), "profile switch rollback pane")
        if step is ProfileSwitchStep.ROLLBACK_RESERVED and "rollback_pane" not in fields:
            rollback_pane, pane = pane, ""
        version = fields.get("version", 0)
        if type(version) is not int or version not in (0, 1):
            raise ValueError("unsupported profile switch journal version")
        source_pane: ProfileSwitchPane | NoSourcePane = NoSourcePane.UNSAVED
        if "source_pane" in fields:
            from scripts.agents.restart import ProfileSwitchPane

            location = pane_reader.json_object(fields["source_pane"], "profile switch source pane")
            source_pane = ProfileSwitchPane(pane_reader.json_text(location.get("session"), "source session"),
                                            pane_reader.json_text(location.get("pane"), "source pane"),
                                            pane_reader.json_text(location.get("terminal"), "source terminal"))
        return cls(saved, datetime.fromisoformat(pane_reader.json_text(fields.get("started"), "profile switch start")),
                   step, pane,
                   pane_reader.json_text(fields.get("destination"), "profile switch destination"),
                   pane_reader.json_text(fields.get("reason", ""), "profile switch reason"), fields.get("account_applied") is True,
                   rollback_owner, exported, rollback_pane, version,
                   pane_reader.json_text(fields.get("herdr_session", ""), "profile switch Herdr session"),
                   pane_reader.json_text(fields.get("terminal", ""), "profile switch terminal"),
                   pane_reader.json_text(fields.get("launch_marker", ""), "profile switch launch marker"),
                   pane_reader.json_text(fields.get("rollback_herdr_session", ""), "profile switch rollback Herdr session"),
                   pane_reader.json_text(fields.get("rollback_terminal", ""), "profile switch rollback terminal"), source_pane)

    def save(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        record: dict[str, object] = {"source": self.source.to_json(), "started": self.started.isoformat(), "step": self.step.value,
                  "pane": self.pane, "destination": self.destination, "reason": self.reason, "account_applied": self.account_applied}
        if isinstance(self.rollback_owner, staff.StaffRow):
            record["rollback_owner"] = self.rollback_owner.to_json()
        if self.source_pane is not NoSourcePane.UNSAVED:
            record["source_pane"] = asdict(self.source_pane)
        if self.step in (ProfileSwitchStep.ROLLBACK_RESERVED, ProfileSwitchStep.ROLLED_BACK):
            record.update(rollback_pane=self.rollback_pane, rollback_herdr_session=self.rollback_herdr_session,
                          rollback_terminal=self.rollback_terminal)
        if self.version:
            record.update(version=self.version, herdr_session=self.herdr_session, terminal=self.terminal_id,
                          launch_marker=self.launch_marker)
        if self.exported is not None:
            record["exported"] = self.exported
        write_text_atomic(path, json.dumps(record, sort_keys=True), new_file_mode=0o600)


def legacy_destination_owner(journal: ProfileSwitchJournal, current: StaffRow, family: staff.NativeFamily) -> bool:
    source, owner = journal.source.ownership, current.ownership
    return (bool(journal.destination) and current.id == journal.source.id and current.current_session == journal.destination
            and isinstance(source, staff.RecordedOwnership) and source.fenced and isinstance(owner, staff.RecordedOwnership)
            and owner.generation == source.generation + 1 and owner.family == family
            and staff.OwnerReceipt(current.id, staff.StaffId(journal.destination), family, owner.host,
                                   journal.started) in current.owner_receipts)


def saved_switch_pane(journal: ProfileSwitchJournal, current: StaffRow, family: staff.NativeFamily, *,
                      legacy_client: herdr.Herdr | None = None) -> ProfileSwitchPane:
    from scripts.agents import restart

    if journal.version and journal.pane and journal.herdr_session and journal.terminal_id:
        return restart.ProfileSwitchPane(journal.herdr_session, journal.pane, journal.terminal_id)
    if (journal.version or legacy_client is None or not journal.pane
            or not legacy_destination_owner(journal, current, family)):
        raise ValueError("the switch has no proved destination pane")
    pane = restart.ProfileSwitchPane(legacy_client.session, journal.pane, legacy_client.command_terminal(journal.pane))
    _ = pane.observe(legacy_client, family, native=journal.destination)
    return pane
