"""Render staff names and role labels with the current Accounts role colors."""
from __future__ import annotations

import html
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Literal, TypedDict

from scripts.accounts import account_colors
from scripts.build_queue.snapshot_codec import public_queue_text, row_text, select_queue_name
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind


@dataclass(frozen=True)
class StaffReference:
    """Mark a staff reference before the caller joins it with other text."""

    name: str


class StaffNamePart(TypedDict):
    kind: Literal["staff"]
    text: str


class ContextTextPart(TypedDict):
    kind: Literal["text"]
    text: str


NamePart = StaffNamePart | ContextTextPart


ROLE_GROUPS = {
    "producer": "producers",
    "showrunner": "showrunners",
    "unit": "units",
    "unit director": "units",
    "merge director": "units",
    "style director": "units",
    "worker": "workers",
}


class RoleLabel(TypedDict):
    opening: str
    css: str


def text_parts(*values: str | StaffReference) -> list[NamePart]:
    """Keep staff references separate from their context text."""
    parts: list[NamePart] = []
    for value in values:
        text = value.name if isinstance(value, StaffReference) else value
        if not text:
            continue
        if isinstance(value, StaffReference):
            parts.append({"kind": "staff", "text": text})
        elif parts and parts[-1]["kind"] == "text":
            parts[-1]["text"] += text
        else:
            parts.append({"kind": "text", "text": text})
    return parts


def parts_text(parts: Sequence[NamePart]) -> str:
    """Keep the original text for plain output and old data readers."""
    return "".join(part["text"] for part in parts)


def row_parts(owner: str, what: str, unit: str) -> list[NamePart]:
    """The parts of `<owner>: <what>`; an owner that is the staff unit is a staff reference."""
    text = row_text(owner, what)
    shown_owner = select_queue_name(owner)
    owner_part = StaffReference(shown_owner) if shown_owner == public_queue_text(unit) else shown_owner
    return text_parts(owner_part, text.removeprefix(shown_owner))


class NameReading(Enum):
    """The caller needs a current role color reading."""

    CURRENT = "current"


def for_page(names: StaffNames | NameReading, members: staff.StaffSnapshot) -> StaffNames:
    return names if isinstance(names, StaffNames) else StaffNames(members)


class StaffNames:
    """One staff snapshot and one color reading for a page render."""

    def __init__(self, members: staff.StaffSnapshot, *, read_colors: bool = True) -> None:
        self.members: staff.StaffSnapshot = members
        self.colors: dict[str, str] = account_colors.role_colors() if read_colors else {}
        candidates: dict[str, list[staff.StaffRow]] = {}
        for member in members.rows:
            parent = members.parent_of(member)
            aliases = (member.id, member.current_session, member.name, member.name + " (" + member.kind + ")",
                       parent.name + "/" + member.name if parent is not None else member.name)
            for alias in set(aliases):
                if alias:
                    candidates.setdefault(alias, []).append(member)
        self.rows: dict[str, staff.StaffRow] = {alias: rows[0] for alias, rows in candidates.items() if len(rows) == 1}

    def style(self, reference: str, *, prop: Literal["color", "--staff-color"] = "color") -> str:
        """Return a color attribute only for an unambiguous staff reference."""
        member = self.rows.get(reference)
        if member is None:
            return ""
        color = self._member_color(member)
        if not isinstance(color, account_colors.StaffRoleColor):
            return ""
        return f' style="{prop}:{color.css}"'

    def html(self, reference: str, text: str = "") -> str:
        """Render one staff name, or escape a name that has no staff record."""
        label = html.escape(text or reference)
        member = self.rows.get(reference)
        if member is None:
            return label
        color = self._member_color(member)
        if not isinstance(color, account_colors.StaffRoleColor):
            return label
        return _role_span_open(color) + label + "</span>"

    def _member_color(self, member: staff.StaffRow) -> account_colors.StaffRoleColor | account_colors.NoAccountColor:
        if is_test_kind(member.kind):
            return self.label_color(base_kind(member.kind))
        return account_colors.staff_role_color(member, self.colors)

    def label_color(self, role: str) -> account_colors.StaffRoleColor | account_colors.NoAccountColor:
        """Resolve the configured color for an explicit role label."""
        group = ROLE_GROUPS.get(role)
        return account_colors.NoAccountColor() if group is None else account_colors.role_color(group, self.colors)

    def role_label(self, role: str, text: str) -> str:
        """Render a role label with escaped text."""
        label = html.escape(text)
        color = self.label_color(role)
        return _role_span_open(color) + label + "</span>" if isinstance(color, account_colors.StaffRoleColor) else label

    def showrunner_kind(self, recipients: tuple[staff.StaffId, ...]) -> Literal["showrunner", "test_showrunner"]:
        """Name the role of a change's showrunner."""
        if len(recipients) == 1:
            row = self.members.by_id(recipients[0])
            if row is not None and row.kind == "test_showrunner":
                return row.kind
        return "showrunner"

    def role_labels(self) -> dict[str, RoleLabel]:
        """Supply validated label colors and spans to JavaScript."""
        return {role: {"opening": _role_span_open(color), "css": color.css}
                for role in ROLE_GROUPS if isinstance(color := self.label_color(role), account_colors.StaffRoleColor)}

    def source(self, identity: staff.StaffId) -> str:
        """Keep a unit's parent and name separate, with their own role colors."""
        member = self.members.by_id(identity)
        if member is None:
            return html.escape(identity)
        parent = self.members.parent_of(member) if base_kind(member.kind) == "unit" else None
        lead = self.html(parent.id, parent.name) + " · " if parent is not None else ""
        return lead + self.html(member.id, member.name)

    def unit_open(self) -> str:
        """Open the span of a unit name in the unit role color, or return "" when the setting has no valid color.

        A page shows a unit in the unit color with this span also when the unit has no staff entry.
        """
        color = account_colors.role_color("units", self.colors)
        return _role_span_open(color) if isinstance(color, account_colors.StaffRoleColor) else ""

    def registry(self) -> dict[str, str]:
        """Supply the same escaped name spans to pages that render in JavaScript."""
        return {alias: self.html(member.id, alias) for alias, member in self.rows.items()}


def _role_span_open(color: account_colors.StaffRoleColor) -> str:
    """Open a span in the role color."""
    return f'<span class="staff-name" data-color-text="{color.key}" style="color:{color.css}">'


@dataclass(frozen=True)
class StaffFileIdentity:
    path: Path
    inode: int
    size: int
    modified: int
    changed: int

    @classmethod
    def current(cls) -> StaffFileIdentity:
        path = staff.record_path()
        info = path.stat()
        return cls(path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class FeedStaffNames:
    """Keep one local staff record for the life of a page feed."""

    def __init__(self) -> None:
        self._records: dict[StaffFileIdentity, staff.StaffSnapshot] = {}

    def read(self) -> StaffNames:
        if not staff.is_owner():
            self._records.clear()
            return read()
        try:
            identity = StaffFileIdentity.current()
        except OSError:
            self._records.clear()
            return read()
        members = self._records.get(identity)
        if members is not None:
            # Session files and role colors can change without a staff edit.
            return StaffNames(replace(members))
        self._records.clear()
        try:
            members = staff.snapshot()
        except staff.StaffUnreadable:
            return StaffNames(staff.StaffSnapshot(()))
        try:
            if identity == StaffFileIdentity.current():
                self._records[identity] = members
        except OSError:
            pass
        return StaffNames(members)


def read() -> StaffNames:
    """Read current staff and role colors for a page without a staff snapshot."""
    try:
        members = staff.snapshot()
    except staff.StaffUnreadable:
        members = staff.StaffSnapshot(())
    return StaffNames(members)


def script(registry: dict[str, str], role_labels: dict[str, RoleLabel] | None = None) -> str:
    """Share the name spans and role labels with JavaScript."""
    values = json.dumps({"values": registry, "roleLabels": role_labels or {}}).replace('<', '\\u003c')
    return '<script>' + SCRIPT.replace('STAFF_NAMES_DATA', values) + '</script>'


SCRIPT = r'''window.staffNames={
 ...STAFF_NAMES_DATA,
 unitOpen:'',
 set(values,unitOpen='',roleLabels=this.roleLabels){this.values=values;this.unitOpen=unitOpen;this.roleLabels=roleLabels;},
 escape(text){return String(text).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#x27;'}[c]));},
 html(text,reference=text){
  const value=this.values[reference];
  if(typeof value!=='string') return this.escape(text);
  if(text===reference) return value;
  const label=this.escape(text);
  return value.startsWith('<span ') ? value.slice(0,value.indexOf('>')+1)+label+'</span>' : label;
 },
 roleLabel(role,text){
  const opening=this.roleLabels[role]?.opening;
  const label=this.escape(text);
  return opening ? opening+label+'</span>' : label;
 },
 unit(text){return this.unitOpen ? this.unitOpen+this.escape(text)+'</span>' : this.html(text);},
 parts(text){return String(text).split(' · ').map(part=>this.html(part)).join(' · ');}
};'''
