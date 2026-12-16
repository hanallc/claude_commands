"""Read and format the colors for account labels and staff roles."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from scripts.lib import conf

if TYPE_CHECKING:
    from scripts.production import staff


@dataclass(frozen=True)
class AccountColor:
    """The terminal escape and CSS color for one valid account color."""
    escape: str
    css: str


@dataclass(frozen=True)
class NoAccountColor:
    """The account label uses the default text color."""


# ANSI names use the standard sixteen colors. Extended names use the xterm color cube.
ACCOUNT_COLOR_NAMES: dict[str, tuple[str, str]] = {
    "black": ("30", "#000000"), "red": ("31", "#800000"),
    "green": ("32", "#008000"), "yellow": ("33", "#808000"),
    "blue": ("34", "#000080"), "magenta": ("35", "#800080"),
    "cyan": ("36", "#008080"), "white": ("37", "#c0c0c0"),
    "bright-black": ("90", "#808080"), "bright-red": ("91", "#ff0000"),
    "bright-green": ("92", "#00ff00"), "bright-yellow": ("93", "#ffff00"),
    "bright-blue": ("94", "#0000ff"), "bright-magenta": ("95", "#ff00ff"),
    "bright-cyan": ("96", "#00ffff"), "bright-white": ("97", "#ffffff"),
    "orange": ("38;5;208", "#ff8700"), "purple": ("38;5;141", "#af87ff"),
    "pink": ("38;5;211", "#ff87af"), "teal": ("38;5;30", "#008787"),
    "brown": ("38;5;137", "#af875f"), "mauve": ("38;5;139", "#af87af"),
}


def account_color(value: str) -> AccountColor | NoAccountColor:
    """Resolve a configured name or hex value for both board readers."""
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        channels = (str(int(value[index:index + 2], 16)) for index in (1, 3, 5))
        return AccountColor("\x1b[38;2;" + ";".join(channels) + "m", value)
    if value in ACCOUNT_COLOR_NAMES:
        code, css = ACCOUNT_COLOR_NAMES[value]
        return AccountColor(f"\x1b[{code}m", css)
    return NoAccountColor()


# The statusline.conf key that colors each account role group's labels.
ROLE_COLOR_KEYS = {"units": "role.unit-director", "showrunners": "role.showrunner", "workers": "role.worker",
                   "producers": "role.producer"}


@dataclass(frozen=True)
class StaffRoleColor:
    """The configured key and valid CSS color for a staff role."""

    key: str
    css: str


def role_colors() -> dict[str, str]:
    """Read the same current color settings as the Accounts board."""
    return conf.read_or_repository("statusline").values(host_only_prefix="model.")


def role_color(group: str, colors: Mapping[str, str]) -> StaffRoleColor | NoAccountColor:
    """Resolve one role group ("units", "showrunners", ...) through the Accounts role keys and color parser."""
    key = ROLE_COLOR_KEYS[group]
    color = account_color(colors.get(key, ""))
    return StaffRoleColor(key, color.css) if isinstance(color, AccountColor) else NoAccountColor()


def staff_role_color(member: staff.StaffRow, colors: Mapping[str, str]) -> StaffRoleColor | NoAccountColor:
    """Resolve the staff kind through the Accounts role keys and color parser."""
    if member.kind == "session":
        return NoAccountColor()
    return role_color("units" if member.kind == "unit" else member.kind + "s", colors)
