"""Write one hold_event build-log row: a Mac, natedev or SSH hold began or ended.

  record.py hold-event <began|ended> <target> <hold key> <holder> <reason> <at> [<until>]

record.py runs this command before its own imports, so a hold-event start loads only this module and store.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TypedDict

from scripts.buildlog import store


class HoldEventRecord(TypedDict):
    kind: str
    v: int
    at: str
    host: str
    target: str
    event: str
    hold_key: str
    holder: str
    reason: str
    until: str


def hold_event(args: list[str]) -> None:
    from scripts.build_targets.target_config import SshTarget, read_targets

    event, target, key, holder, reason, at = args[:6]
    if event not in ("began", "ended") or len(args) not in (6, 7):
        raise ValueError("invalid hold-event arguments")
    if target not in ("mac", "natedev"):
        if not any(item.name == target and isinstance(item, SshTarget) for item in read_targets()):
            raise ValueError(f"unknown SSH hold target: {target}")
    instant = datetime.fromisoformat(at)
    if instant.utcoffset() is None:
        raise ValueError("hold-event at needs an offset")
    until = args[6] if len(args) == 7 else ""
    if until and datetime.fromisoformat(until).utcoffset() is None:
        raise ValueError("hold-event until needs an offset")
    host = store.host_name()
    record: HoldEventRecord = {
        "kind": "hold_event", "v": store.RECORD_VERSION,
        "at": instant.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "host": host, "target": target, "event": event, "hold_key": key,
        "holder": holder, "reason": reason, "until": until,
    }
    store.append_line(store.host_file(host, instant.timestamp()), record)


def main(args: list[str]) -> int:
    """Run record.py hold-event with record.py's error rule: the recorder never fails its caller."""
    try:
        hold_event(args)
    except Exception:  # noqa: BLE001 -- the recorder never fails the build it records
        store.note_error(f"record.py {' '.join(['hold-event', *args])[:500]}")
    return 0
