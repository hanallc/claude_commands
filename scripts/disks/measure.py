"""Read the cargo-tonnage report and request a new walk."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Literal, NotRequired, TypedDict, cast

from scripts.lib import conf

MOUNT_TABLE = Path("/proc/self/mountinfo")
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class Mount:
    """One line of the mount table: the file system, its folder that the mount shows, and where it shows."""

    device: str
    root: PurePath
    point: PurePath


def read_mounts(table: Path = MOUNT_TABLE) -> tuple[Mount, ...]:
    """Read the mounts in mount order from the Linux table or a supplied file."""
    if sys.platform != "linux" and table == MOUNT_TABLE:
        return ()
    try:
        lines = table.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()

    def path(text: str) -> PurePath:
        return PurePath(MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), text))

    return tuple(Mount(fields[2], path(fields[3]), path(fields[4])) for fields in map(str.split, lines) if len(fields) > 4)


class SizeSample(TypedDict):
    bytes: int
    measured_at: int | None


class Walk(TypedDict):
    path: str
    state: Literal["walking", "ready", "error"]
    walked_at: int | None
    error: str | None
    attempt_id: NotRequired[str | None]


class RootReport(Walk):
    folders: dict[str, SizeSample]


class SizeReport(TypedDict):
    version: Literal[2]
    updated_at: int
    roots: list[RootReport]


class RewalkRequest(TypedDict):
    updated_at: int
    roots: list[Walk]
    failures: list[str]


def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object in the size report")
    return cast(dict[str, object], value)


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _timestamp(value: object) -> bool:
    return value is None or _whole(value)


def read_report(path: Path) -> SizeReport:
    """Read one complete version 2 report."""
    report = _object(cast(object, json.loads(path.read_bytes())))
    roots = report.get("roots")
    version = report.get("version")
    if not _whole(version) or version != 2 or not _whole(report.get("updated_at")) or not isinstance(roots, list):
        raise ValueError("expected a version 2 size report")
    seen: set[str] = set()
    for value in cast(list[object], roots):
        root = _object(value)
        name, reason = root.get("path"), root.get("error")
        if (not isinstance(name, str) or not name.startswith("/") or name in seen
                or root.get("state") not in ("walking", "ready", "error")
                or "walked_at" not in root or not _timestamp(root["walked_at"]) or "error" not in root
                or (reason is not None and not isinstance(reason, str))):
            raise ValueError("invalid root in the size report")
        attempt = root.get("attempt_id")
        if attempt is not None and (not isinstance(attempt, str) or not attempt):
            raise ValueError("invalid attempt ID in the size report")
        seen.add(name)
        for folder, value in _object(root.get("folders")).items():
            sample = _object(value)
            if ((folder != name and not folder.startswith(name.rstrip("/") + "/"))
                    or not _whole(sample.get("bytes")) or "measured_at" not in sample
                    or not _timestamp(sample["measured_at"])):
                raise ValueError("invalid folder in the size report")
    return cast(SizeReport, report)


class ReportSamples:
    """Keep the last complete samples for each root."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._path: Path | None = None
        self._complete: dict[str, dict[str, SizeSample]] = {}

    def read(self, settings: conf.ConfigRead) -> SizeReport:
        path = Path(os.path.expanduser(settings.text("tonnage_file")))
        with self._lock:
            report = read_report(path)
            if path != self._path:
                self._path = path
                self._complete.clear()
            complete: dict[str, dict[str, SizeSample]] = {}
            for root in report["roots"]:
                name = root["path"]
                if root["state"] == "ready":
                    complete[name] = root["folders"]
                elif name in self._complete:
                    complete[name] = root["folders"] = self._complete[name]
                else:
                    root["folders"] = {
                        folder: {"bytes": 0, "measured_at": None} for folder in root["folders"]
                    }
            self._complete = complete
        return report


def rewalk(report: SizeReport, timeout_seconds: int) -> RewalkRequest:
    """Request each root and keep its state from before the request."""
    targets: list[Walk] = []
    failures: list[str] = []
    for root in report["roots"]:
        path = root["path"]
        if root["state"] != "walking":
            try:
                result = subprocess.run(["cargo-tonnage", "rewalk", "--root", path], capture_output=True,
                                        text=True, errors="replace", timeout=timeout_seconds, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                failures.append(f"{path}: {error}")
                continue
            if result.returncode:
                lines = result.stderr.strip().splitlines()
                cause = lines[0] if lines else f"cargo-tonnage exited {result.returncode}"
                failures.append(f"{path}: {cause}")
                continue
        target: Walk = {"path": path, "state": root["state"], "walked_at": root["walked_at"], "error": root["error"]}
        if "attempt_id" in root:
            target["attempt_id"] = root["attempt_id"]
        targets.append(target)
    return {"updated_at": report["updated_at"], "roots": targets, "failures": failures}


def main(argv: Sequence[str] | None = None) -> int:
    from scripts.disks import capacity

    _ = argparse.ArgumentParser(description="Publish drive capacity.").parse_args(argv)
    _ = capacity.publish(conf.read("disks"), force=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
