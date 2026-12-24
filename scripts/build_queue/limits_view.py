"""Read the lane limits and the target switches that a page shows and saves."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from scripts.build_targets import target_config
from scripts.lib import conf


LANE_SETTINGS_DOCUMENT = "build_targets"
LANE_TARGETS = ("hana-gpu", "natedev", "mac", "mac-linux", "claude-aws")


class LocalRole(StrEnum):
    HOME = "home"
    NATIVE = "native"
    GUEST = "guest"
    OTHER = "other"


@dataclass(frozen=True)
class TargetSwitch:
    key: str
    value: str | None
    editable: bool


def switch_value(value: str) -> str:
    """Return the stored spelling of a valid target switch."""
    _ = conf.on_off(value)
    return value


def target_switches(config: conf.ConfigRead, names: Iterable[str] = LANE_TARGETS) -> dict[str, TargetSwitch]:
    """Read the live switches for the target columns."""
    entries = config.settings
    if not isinstance(entries, dict):
        return {}
    switches: dict[str, TargetSwitch] = {}
    for target in names:
        key = f"enabled.{target}"
        if key not in entries and config.effective_key(key) not in entries:
            continue
        live = config.origin(key, switch_value)
        value = live.value if isinstance(live, conf.UsableLiveValue) else None
        editable = value is not None and key in entries and conf.host_override(entries, key) is None
        switches[target] = TargetSwitch(key, value, editable)
    return switches


def editable_lane_count(value: str) -> str:
    """Return the lane count used by the plus and minus buttons."""
    if len(value) <= 64 and value.isascii() and value.isdecimal():
        return str(int(value))
    raise ValueError("Enter a nonnegative whole number for the lane limit.")


def local_role(target: target_config.Target) -> LocalRole:
    """Tell the home machine, a native Mac and a Linux guest apart from the other targets."""
    if isinstance(target, target_config.LocalTarget):
        return LocalRole.HOME
    if target.platform == "macos":
        return LocalRole.NATIVE
    return LocalRole.GUEST if target_config.is_gate_guest(target) else LocalRole.OTHER


def lane_keys(config: conf.ConfigRead, target: str) -> list[str]:
    """Return the lane keys of a target without the host overrides."""
    return [key for key in config.keys() if re.fullmatch(rf"lanes\.{re.escape(target)}\.[a-z0-9][a-z0-9_-]*(?:\.gpu_tests)?", key)]


def lane_settings(config: conf.ConfigRead) -> dict[str, str]:
    """Return the live value of each lane limit that a page can save."""
    entries = config.settings
    if not isinstance(entries, dict):
        return {}
    names = ["natedev", "mac", "mac-linux"]
    if "targets" in entries:
        try:
            names += [target.name for target in target_config.read_targets(
                configuration=config, purpose=target_config.RegistryRead.PLACEMENT) if local_role(target) is not LocalRole.OTHER]
        except conf.Unusable:
            pass
    keys = [key for name in dict.fromkeys(names) for key in lane_keys(config, name)]
    keys += ["lanes.claude-aws.claude_commands", "lanes.hana-gpu.hana.gpu_tests"]
    settings: dict[str, str] = {}
    for key in keys:
        if key in entries and conf.host_override(entries, key) is None:
            live = config.origin(key, editable_lane_count)
            if isinstance(live, conf.UsableLiveValue):
                settings[key] = live.value
    return settings
