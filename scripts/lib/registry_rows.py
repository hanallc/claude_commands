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
RoleSettingName = Literal["model", "service_tier", "compact_window"]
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
                     if _supports_role(self.role, self.components))


def _supports_role(role: RoleKind, components: tuple[str, ...]) -> bool:
    if role == "message_review" and components != ("reviewer",):
        return False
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
    if len(components) > (2 if role == "unit" else 1) or not _supports_role(role, components):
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


def parse_role_address(key: str, setting: RoleSettingName = "model") -> RoleKey:
    """Parse a key from an approved settings section."""
    base, dot, name = key.partition(".")
    if base == "design_reviewer":
        base = "reviewer"
    return parse_role_key(f"{base}{dot}{name}.{setting}")


def role_row_key(row: RegistryRow) -> RoleKey | None:
    """Map a stored settings row to its role and setting."""
    for setting, section in ROLE_SECTIONS.items():
        if row.section == section:
            return parse_role_address(row.key, setting)
    return None


class ObsoleteRoleSection(ValueError):
    def __init__(self, section: str) -> None:
        super().__init__(f"models.conf: obsolete section [{section}]. Use [roles]")


def _has_approved_role_addresses(parsed: list[RegistryRow]) -> bool:
    """Check the format markers that distinguish named profiles from Dec 8 keys."""
    if any(row.section == "service_tiers" for row in parsed):
        return True
    roles = {row.key: row.value for row in parsed if row.section == "roles" and row.key}
    for key, value in roles.items():
        suffix = key.split(".")[-1]
        if suffix not in (*ROLE_SETTINGS, "code_mode") or (suffix != "model" and value.startswith(("claude:", "codex:"))):
            return True
    return False


def configuration_rows(text: str) -> tuple[RegistryRow, ...]:
    """Index each setting by its role and setting name."""
    other: list[RegistryRow] = []
    role_rows: dict[str, RegistryRow] = {}
    parsed = records(text)
    for row in parsed:
        if not row.key:
            if (row.section.partition(".")[0] in ("production", "direct", "director", "design_roles", "producer_defaults")
                    or row.section in ("assignments", "role_service_tiers")):
                raise ObsoleteRoleSection(row.section)
            other.append(row)
            continue
        address, dot, suffix = row.key.rpartition(".")
        if row.section == "roles" and dot and suffix in ROLE_SETTINGS:
            if "." in address or row.key == "producer.model":
                raise ObsoleteRoleSection(row.section)
            if suffix == "model":
                if not _has_approved_role_addresses(parsed):
                    raise ObsoleteRoleSection(row.section)
            elif not row.value.startswith(("claude:", "codex:")):
                raise ObsoleteRoleSection(row.section)
        if row.section == "compact_windows":
            try:
                key = role_row_key(row)
            except ValueError:
                other.append(row)
                continue
        else:
            key = role_row_key(row)
        if key is None:
            other.append(row)
            continue
        if "=" not in row.line.partition("#")[0]:
            raise ValueError(f"missing value separator for role key {row.key!r}")
        encoded = key.encoded()
        role_rows[encoded] = RegistryRow("roles", encoded, row.value, row.line)
    return (*other, *role_rows.values())


def role_values(text: str) -> dict[tuple[str, str], str]:
    """Read role settings at their internal addresses alongside other rows."""
    return {(row.section, row.key): row.value for row in configuration_rows(text) if row.key}


def parse_registry(text: str) -> dict[str, dict[str, str]]:
    """Parse sections and rows from registry text, including empty sections."""
    sections: dict[str, dict[str, str]] = {}
    for row in records(text):
        section = sections.setdefault(row.section, {})
        if row.key:
            section[row.key] = row.value
    return sections


def role_write_address(key: RoleKey) -> tuple[str, str]:
    """Give the section and key to write for a role setting."""
    name = key.encoded().removesuffix(f".{key.setting}")
    if key.role == "reviewer":
        name = "design_reviewer" + name.removeprefix("reviewer")
    return ROLE_SECTIONS[key.setting], name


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


def move_role_rows(text: str, old: RoleKey, new: RoleKey) -> list[RowChange]:
    """Move the named settings to the selected address."""
    if old == new:
        return []
    current = role_values(text)
    edits: list[RowChange] = []
    for source, destination in zip(old.settings(), new.settings(), strict=True):
        if ("roles", source) not in current:
            continue
        value = current["roles", source]
        if current.get(("roles", destination), value) != value:
            raise ValueError(f"cannot move {source}: {destination} already has a different [roles] row")
        old_address = role_write_address(parse_role_key(source))
        new_address = role_write_address(parse_role_key(destination))
        edits.extend((RowChange(*old_address, ""), RowChange(*new_address, f"{new_address[1]}={value}")))
    return edits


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
