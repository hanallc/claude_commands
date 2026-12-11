"""Resolve the model registry path. Parse and replay its rows."""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Literal, NamedTuple, cast, get_args
from urllib.parse import unquote_to_bytes


RoleKind = Literal["producer", "showrunner", "unit", "worker", "designer", "reviewer", "message_review"]
_ROLE_KINDS = cast(tuple[RoleKind, ...], get_args(RoleKind))
RoleSettingName = Literal["model", "service_tier", "compact_window", "code_mode"]
ROLE_SETTINGS = cast(tuple[RoleSettingName, ...], get_args(RoleSettingName))
CompactRole = Literal["producer", "showrunner", "unit", "worker"]
COMPACT_ROLES = cast(tuple[CompactRole, ...], get_args(CompactRole))
ROLE_SECTIONS: Mapping[RoleSettingName, str] = {
    "model": "roles", "service_tier": "service_tiers", "compact_window": "compact_windows",
}


class RoleKey(NamedTuple):
    role: RoleKind
    components: tuple[str, ...]
    setting: RoleSettingName

    def encoded(self) -> str:
        address = (self.role, "/".join(encode_component(name) for name in self.components), self.setting)
        return ".".join(part for part in address if part)

    def settings(self) -> tuple[str, ...]:
        """Give the setting keys at this role address."""
        return tuple(self._replace(setting=setting).encoded() for setting in ROLE_SETTINGS
                     if _supports_setting(self.role, self.components, setting))


def _supports_setting(role: RoleKind, components: tuple[str, ...], setting: RoleSettingName) -> bool:
    if role == "message_review":
        return components == ("reviewer",) and setting == "model"
    if setting == "code_mode":
        return role in ("showrunner", "unit")
    return True


def encode_component(name: str) -> str:
    """Encode one profile name component as UTF-8 bytes."""
    if not name:
        raise ValueError("a role key component must have a name")
    return "".join(chr(byte) if byte in b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                   else f"%{byte:02X}" for byte in name.encode("utf-8"))


def decode_component(encoded: str) -> str:
    """Decode one canonical profile name component."""
    name = unquote_to_bytes(encoded).decode("utf-8")
    if encode_component(name) != encoded:
        raise ValueError(f"noncanonical role key component {encoded!r}")
    return name


def parse_role_key(key: str) -> RoleKey:
    parts = key.split(".")
    if len(parts) not in (2, 3) or parts[0] not in _ROLE_KINDS or parts[-1] not in ROLE_SETTINGS:
        raise ValueError(f"invalid role key {key!r}")
    role = parts[0]
    setting = parts[-1]
    components = tuple(decode_component(part) for part in parts[1].split("/")) if len(parts) == 3 else ()
    if len(components) > (2 if role == "unit" else 1) or not _supports_setting(role, components, setting):
        raise ValueError(f"invalid role key {key!r}")
    return RoleKey(role, components, setting)


def registry_path(environment: Mapping[str, str] | None = None) -> Path:
    """Resolve the worker's registry path or the current configuration folder."""
    settings = os.environ if environment is None else environment
    if worker_registry := settings.get("MODELS_CONFIG_FILE"):
        return Path(worker_registry)
    if configured := settings.get("CONF_DIR"):
        return Path(configured).expanduser() / "models.conf"
    home = Path(settings.get("HOME") or Path.home())
    return home / ".claude/config/models.conf"


class RegistryRow(NamedTuple):
    section: str
    key: str
    value: str
    line: str


class RowChange(NamedTuple):
    section: str
    key: str
    replacement: str  # An empty string deletes the row.


def _indexed_records(lines: Iterable[str]) -> Iterator[tuple[int, RegistryRow]]:
    section = ""
    for index, line in enumerate(lines):
        content = line.partition("#")[0].strip()
        if not content:
            continue
        if content.startswith("[") and content.endswith("]"):
            section = content[1:-1]
            yield index, RegistryRow(section, "", "", line)
        else:
            key, separator, value = content.partition("=")
            yield index, RegistryRow(section, key.strip(), value.strip() if separator else "", line)


def records(text: str) -> list[RegistryRow]:
    return [row for _, row in _indexed_records(text.splitlines())]


def approved_role_form(text: str) -> bool:
    """Check for unsuffixed model rows in the installed file."""
    sections = parse_registry(text)
    role_rows = sections.get("roles", {})
    return ("roles" in sections and "assignments" not in sections
            and ("service_tiers" in sections or not role_rows
                 or any(key.split(".")[-1] not in ROLE_SETTINGS
                        or (key.split(".")[-1] != "model" and value.startswith(("claude:", "codex:")))
                        for key, value in role_rows.items())))


def parse_role_address(key: str, setting: RoleSettingName = "model") -> RoleKey:
    """Parse a key from an approved settings section."""
    base, dot, name = key.partition(".")
    if base == "design_reviewer":
        base = "reviewer"
    return parse_role_key(f"{base}{dot}{name}.{setting}")


def role_row_key(row: RegistryRow, *, approved: bool | None = None) -> RoleKey | None:
    """Convert a stored address to the role setting used by callers."""
    if row.section == "roles":
        if approved is False or (approved is None and row.key.split(".")[-1] in ROLE_SETTINGS and "." in row.key):
            return parse_role_key(row.key)
        return parse_role_address(row.key)
    if row.section == "role_service_tiers":
        return parse_role_key(f"{row.key}.service_tier")
    for setting, section in ROLE_SECTIONS.items():
        if row.section == section:
            return parse_role_address(row.key, setting)
    return None


def configuration_rows(text: str) -> tuple[RegistryRow, ...]:
    """Read the approved settings or the installed assignment settings."""
    sections = parse_registry(text)
    approved = approved_role_form(text)
    if "assignments" not in sections and (
            "role_service_tiers" in sections or any(
                key.count(".") > 1 or (not approved and key.partition(".")[2] in ROLE_SETTINGS)
                for key in sections.get("roles", {}))):
        raise ValueError("the Dec 8 role settings require migration")
    return _configuration_rows(text, approved=approved)


def migration_rows(text: str) -> tuple[RegistryRow, ...]:
    """Read both source forms for migration."""
    return _configuration_rows(text, approved=approved_role_form(text), migration=True)


def _configuration_rows(text: str, *, approved: bool, migration: bool = False) -> tuple[RegistryRow, ...]:
    other: list[RegistryRow] = []
    role_rows: dict[str, RegistryRow] = {}
    current: set[str] = set()
    for row in records(text):
        if row.section == "compact_windows" and row.key and row.key not in COMPACT_ROLES:
            if approved or migration:
                try:
                    key = parse_role_address(row.key, "compact_window")
                except ValueError:
                    key = None
            else:
                key = None
        else:
            key = role_row_key(row, approved=approved) if row.key else None
        if key is None:
            other.append(row)
        else:
            if "=" not in row.line.partition("#")[0]:
                raise ValueError(f"missing value separator for role key {row.key!r}")
            encoded = key.encoded()
            if row.section == "roles":
                current.add(encoded)
            elif encoded in current:
                continue
            role_rows[encoded] = RegistryRow("roles", encoded, row.value, row.line)
    return (*other, *role_rows.values())


def role_values(text: str) -> dict[tuple[str, str], str]:
    """Read role settings at current addresses alongside all other rows."""
    return {(row.section, row.key): row.value for row in configuration_rows(text) if row.key}


def without_sections(text: str, sections: frozenset[str]) -> str:
    """Remove each selected section and its rows."""
    lines = text.splitlines(keepends=True)
    removed = False
    headers = {index: row.section for index, row in _indexed_records(lines) if not row.key}
    kept: list[str] = []
    for index, line in enumerate(lines):
        if index in headers:
            removed = headers[index] in sections
        if not removed:
            kept.append(line)
    return "".join(kept)


def parse_registry(text: str) -> dict[str, dict[str, str]]:
    """Parse sections and rows from registry text, including empty sections."""
    sections: dict[str, dict[str, str]] = {}
    for row in records(text):
        section = sections.setdefault(row.section, {})
        if row.key:
            section[row.key] = row.value
    return sections


def role_write_address(key: RoleKey, *, role_first: bool, approved: bool = False) -> tuple[str, str]:
    """Keep the installed tier and window addresses before publication."""
    encoded = key.encoded()
    if approved and key.setting in ROLE_SECTIONS:
        name = encoded.removesuffix(f".{key.setting}")
        if key.role == "reviewer":
            name = "design_reviewer" + name.removeprefix("reviewer")
        return ROLE_SECTIONS[key.setting], name
    if role_first or key.setting in ("model", "code_mode"):
        return "roles", encoded
    section = {"service_tier": "role_service_tiers", "compact_window": "compact_windows"}[key.setting]
    return section, encoded.removesuffix(f".{key.setting}")


def rows(text: str) -> dict[tuple[str, str], RegistryRow]:
    return {(row.section, row.key): row for row in records(text)
            if row.key and "=" in row.line.partition("#")[0]}


def replay_pending(head: str, local: str, target: str) -> str:
    """Put the rows that local changed from head onto target."""
    return replay(target, changes(head, local), False)


def changes(before: str, after: str) -> list[RowChange]:
    previous, wanted = rows(before), rows(after)
    return [RowChange(section, key, wanted[section, key].line if (section, key) in wanted else "")
            for section, key in dict.fromkeys([*previous, *wanted])
            if previous.get((section, key), RegistryRow(section, key, "", "")).value
            != wanted.get((section, key), RegistryRow(section, key, "", "")).value
            or ((section, key) in previous) != ((section, key) in wanted)]


def values(text: str) -> dict[tuple[str, str], str]:
    return {address: row.value for address, row in rows(text).items()}


def move_role_rows(text: str, old: RoleKey, new: RoleKey, *, role_first: bool) -> list[RowChange]:
    """Move the named settings to the selected address."""
    if old == new:
        return []
    current = role_values(text)
    approved = approved_role_form(text)
    edits: list[RowChange] = []
    for source, destination in zip(old.settings(), new.settings(), strict=True):
        if ("roles", source) not in current:
            continue
        value = current["roles", source]
        if current.get(("roles", destination), value) != value:
            raise ValueError(f"cannot move {source}: {destination} already has a different [roles] row")
        old_address = role_write_address(parse_role_key(source), role_first=role_first, approved=approved)
        new_address = role_write_address(parse_role_key(destination), role_first=role_first, approved=approved)
        edits.extend((RowChange(*old_address, ""), RowChange(*new_address, f"{new_address[1]}={value}")))
    return edits


def approved_role_edits(changes: Iterable[RowChange]) -> list[RowChange]:
    """Give role edits their addresses in the approved file."""
    translated: list[RowChange] = []
    for change in changes:
        key = role_row_key(RegistryRow(change.section, change.key, "", ""))
        if key is None:
            translated.append(change)
            continue
        section, name = role_write_address(key, role_first=True, approved=True)
        value = change.replacement.partition("=")[2]
        translated.append(RowChange(section, name, f"{name}={value}" if change.replacement else ""))
    return translated


def replay_role_edits(text: str, edits: Iterable[RowChange]) -> str:
    """Apply stored row edits and remove superseded legacy addresses."""
    changes = list(edits)
    if approved_role_form(text):
        return replay(text, changes, False)
    keys = {edit.key for edit in changes if edit.section == "roles" and edit.key.rpartition(".")[2] in ROLE_SETTINGS}
    if keys:
        for row in records(text):
            if row.key and (key := role_row_key(row)) is not None:
                encoded = key.encoded()
                if encoded in keys and (row.section, row.key) != ("roles", encoded):
                    changes.append(RowChange(row.section, row.key, ""))
    return replay(text, changes, False)


def catalog_text(before: str, after: str) -> str:
    catalog = [change for change in changes(before, after)
               if change.section in ("codex.agents", "codex.families")]
    return replay(before, catalog, True)


def version(model: str) -> tuple[int, ...]:
    match = re.match(r"gpt-([0-9]+(?:\.[0-9]+)*)-", model)
    return tuple(int(part) for part in match[1].split(".")) if match else ()


def additive_line(change: RowChange, current: dict[tuple[str, str], RegistryRow]) -> str:
    """Union efforts and retain the newest family target across machine catalogs."""
    prior = current.get((change.section, change.key))
    if not change.replacement:
        return prior.line if prior else ""
    value = change.replacement.partition("#")[0].split("=", 1)[1].strip()
    if prior and change.section == "codex.agents":
        efforts = dict.fromkeys(item.strip() for item in f"{prior.value},{value}".split(",") if item.strip())
        value = ",".join(efforts)
    elif prior and change.section == "codex.families" and version(prior.value) >= version(value):
        return prior.line
    return f"{change.key}={value}"


def space_groups(text: str) -> str:
    """Put a blank line between a key row and the next comment or section."""
    lines: list[str] = []
    previous_is_key = False
    for line in text.splitlines(keepends=True):
        content = line.partition("#")[0].strip()
        section = content.startswith("[") and content.endswith("]")
        if previous_is_key and (section or line.lstrip().startswith("#")):
            lines.append("\n")
        lines.append(line)
        previous_is_key = not section and "=" in content
    return "".join(lines)


def _after_comments(lines: list[str], index: int) -> int:
    """Give the last comment line directly below a section line, so a first row joins its comment block."""
    while index + 1 < len(lines) and lines[index + 1].lstrip().startswith("#"):
        index += 1
    return index


def replay(text: str, edits: list[RowChange], additive_catalog: bool) -> str:
    source = text.splitlines()
    current: dict[tuple[str, str], RegistryRow] = {}
    addresses: dict[int, tuple[str, str]] = {}
    insert_after = {"": -1}
    for index, row in _indexed_records(source):
        if row.key and "=" in row.line.partition("#")[0]:
            address = row.section, row.key
            current[address] = row
            addresses[index] = address
        elif not row.key and row.line.lstrip().startswith("["):
            insert_after[row.section] = _after_comments(source, index)
    replacements = {(change.section, change.key):
                    additive_line(change, current) if additive_catalog and change.section in (
                        "codex.agents", "codex.families") else change.replacement
                    for change in edits}

    for index, address in addresses.items():
        source[index] = replacements.get(address, source[index])
        if source[index]:
            insert_after[address[0]] = index

    new_rows: dict[int, list[str]] = {}
    new_sections: dict[str, list[str]] = {}
    for address, line in replacements.items():
        if address in current or not line:
            continue
        section = address[0]
        if section in insert_after:
            new_rows.setdefault(insert_after[section], []).append(line)
        else:
            new_sections.setdefault(section, []).append(line)

    lines = new_rows.get(-1, []).copy()
    for index, line in enumerate(source):
        if line or index not in addresses:
            lines.append(line)
        lines.extend(new_rows.get(index, ()))
    for section, section_rows in new_sections.items():
        lines.extend(["", f"[{section}]", *section_rows])
    return space_groups("\n".join(lines) + "\n")
