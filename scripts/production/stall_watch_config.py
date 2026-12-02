"""Read the stall watch settings without the imports of the stall watch."""

from __future__ import annotations

from scripts.lib import conf


def watch_config(*, status_defaults: bool = False) -> dict[str, str]:
    """Read the current watch settings and recover missing status patterns when requested."""
    settings = conf.read("stall_watch")
    fields = settings.values()
    if status_defaults:
        for key in ("paused_status_pattern", "external_wait_pattern", "external_owner_pattern",
                    "holding_party_pattern", "login_limit_pattern"):
            if key not in fields:
                fields[key] = settings.text(key)
    return fields
