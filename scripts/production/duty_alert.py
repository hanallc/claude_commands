"""Route alerts to the staff member who holds the configured duty."""
from __future__ import annotations

from dataclasses import dataclass

from scripts.lib import conf
from scripts.message.address import STAFF_PREFIX
from scripts.production import staff


class FallbackUnavailable(conf.Unusable):
    """The duty has no holder and the console owner cannot receive the alert."""


@dataclass(frozen=True)
class Recipient:
    staff_id: staff.StaffId
    missing_duty: staff.Duty | None = None

    @property
    def address(self) -> str:
        return f"{STAFF_PREFIX}{self.staff_id}"

    def message(self, text: str) -> str:
        duty = self.missing_duty
        if duty is None:
            return text
        return f"No staff row holds {duty}; run agents duty move {duty} --to STAFF.\n{text}"


def parse(key: str, value: str) -> staff.Duty:
    """Read a duty name and identify the key when the value is invalid."""
    try:
        return staff.Duty(value)
    except ValueError as error:
        raise conf.Unusable(f"{key}={value!r}: unknown staff duty") from error


def default_owner(duty: staff.Duty, record: staff.StaffSnapshot) -> staff.StaffId:
    """Return the default console owner when no holder of the duty can receive the alert."""
    try:
        owner = conf.read("console").text("owner.default")
    except conf.Unusable as error:
        raise FallbackUnavailable(str(error)) from error
    member = record.resolve_member_reference(owner)
    if not isinstance(member, staff.StaffRow) or member not in staff.active(record, member.kind):
        raise FallbackUnavailable(f"owner.default={owner!r}: no unique staff row for the {duty} alert")
    return member.id


def recipient(duty: staff.Duty, record: staff.StaffSnapshot | None = None) -> Recipient:
    """Use the duty holder or the default console owner from the same snapshot."""
    record = staff.snapshot() if record is None else record
    try:
        holder = staff.duty_holder(record, duty)
    except staff.StaffRefused as error:
        raise conf.Unusable(str(error)) from error
    if isinstance(holder, staff.StaffRow):
        return Recipient(holder.id)
    return Recipient(default_owner(duty, record), duty)


def configured(settings: conf.ConfigRead, key: str, record: staff.StaffSnapshot | None = None) -> Recipient:
    return recipient(parse(key, settings.text(key)), record)
