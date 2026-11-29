"""Read the stall watch settings without the imports of the stall watch."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from scripts.lib import conf_reads

WATCH_DEFAULTS = Path(__file__).resolve().parents[2] / "config/stall_watch.conf"


def watch_config(*, status_defaults: bool = False, packaged_only: bool = False,
                 defaults: Path = WATCH_DEFAULTS) -> Mapping[str, str]:
    """Read person-edited settings at use, without an import-time cache."""
    path = defaults if packaged_only else Path(os.environ.get("STALL_WATCH_CONFIG") or defaults)
    paths = (defaults, path) if status_defaults and path != defaults else (path,)
    fields: dict[str, str] = {}
    shifts: dict[str, conf_reads.ShiftedConfigKey] = {}
    for source in paths:
        try:
            content = conf_reads.read_text(source)
        except FileNotFoundError:
            if status_defaults and source != defaults:
                continue
            raise
        origins = conf_reads.shift_origins(source, content)
        for line in content.splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                fields[key] = value
                if (origin := origins.get(key)) is not None:
                    shifts[key] = origin
                elif shifts:
                    _ = shifts.pop(key, None)
    return conf_reads.ShiftTracedValues(fields, shifts) if shifts else fields
