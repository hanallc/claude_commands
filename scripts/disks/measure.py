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

from scripts.lib import atomic_file, conf

MOUNT_TABLE = Path("/proc/self/mountinfo")
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
COMPLETE_SAMPLES_FILE = ".review-link-disks-complete.json"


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
    attempt_id: NotRequired[int]


class RootReport(Walk):
    folders: dict[str, SizeSample]


class ReportTime(TypedDict):
    updated_at: int
    publication_ns: NotRequired[str]


class SizeReport(ReportTime):
    version: Literal[2]
    roots: list[RootReport]


class NoCompleteSamples:
    """There are no saved folder sizes for this report."""


class StaleSizeReport(ValueError):
    """The report is older than the active fault."""


class RewalkRequest(ReportTime):
    roots: list[Walk]
    failures: list[str]


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object in the size report")
    return cast(dict[str, object], value)


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _timestamp(value: object) -> bool:
    return value is None or _whole(value)


def read_report(path: Path) -> SizeReport:
    """Read one complete version 2 report."""
    return _parse_report(_object(cast(object, json.loads(path.read_bytes()))))


def _parse_report(report: Mapping[str, object], *, samples_only: bool = False) -> SizeReport:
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
        if "attempt_id" in root:
            attempt = root["attempt_id"]
            if type(attempt) is not int or not 0 <= attempt < 1 << 64:
                if not samples_only:
                    raise ValueError("invalid attempt ID in the size report")
                # The cache supplies folder sizes. Older caches can contain string IDs.
                del root["attempt_id"]
        seen.add(name)
        for folder, value in _object(root.get("folders")).items():
            sample = _object(value)
            if ((folder != name and not folder.startswith(name.rstrip("/") + "/"))
                    or not _whole(sample.get("bytes")) or "measured_at" not in sample
                    or not _timestamp(sample["measured_at"])):
                raise ValueError("invalid folder in the size report")
    return cast(SizeReport, report)


class ReportSamples:
    """Keep the last complete samples for each root across server restarts."""

    def __init__(self, cache: Path | None = None) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._cache: Path | None = cache
        self._path: Path | None = None
        self._complete: dict[str, RootReport] = {}
        self._saved: dict[str, RootReport] = {}

    def _read_cache(self, source: Path) -> SizeReport | NoCompleteSamples:
        if self._cache is None:
            return NoCompleteSamples()
        try:
            data = _object(cast(object, json.loads(self._cache.read_bytes())))
            if data.get("source") != str(source):
                return NoCompleteSamples()
            report = _parse_report(data, samples_only=True)
        except FileNotFoundError:
            return NoCompleteSamples()
        except (OSError, ValueError) as error:
            print(f"disks complete samples: {error}", file=sys.stderr)
            return NoCompleteSamples()
        return {"version": 2, "updated_at": report["updated_at"],
                "roots": [root for root in report["roots"] if root["state"] == "ready"]}

    def last_complete(self, settings: conf.ConfigRead) -> SizeReport | NoCompleteSamples:
        """Read the saved sizes when a live report is absent."""
        with self._lock:
            return self._read_cache(_report_path(settings))

    def _save_cache(self, source: Path, updated_at: int, complete: dict[str, RootReport]) -> None:
        if self._cache is None or complete == self._saved:
            return
        data = {"version": 2, "source": str(source), "updated_at": updated_at, "roots": list(complete.values())}
        try:
            atomic_file.write_text_atomic(self._cache, json.dumps(data), new_file_mode=0o600)
        except OSError as error:
            print(f"disks complete samples: {error}", file=sys.stderr)
        else:
            self._saved = complete

    def read(self, settings: conf.ConfigRead, *, updated_since: int = 0) -> SizeReport:
        path = _report_path(settings)
        with self._lock:
            with path.open("rb") as stream:
                report = _parse_report(_object(cast(object, json.load(stream))))
                report["publication_ns"] = str(os.fstat(stream.fileno()).st_mtime_ns)
            if report["updated_at"] < updated_since:
                raise StaleSizeReport("The size report has not been updated.")
            if path != self._path:
                self._path = path
                cached = self._read_cache(path)
                self._complete = self._saved = (
                    {root["path"]: root for root in cached["roots"]}
                    if isinstance(cached, dict) and cached["updated_at"] <= report["updated_at"] else {})
            complete: dict[str, RootReport] = {}
            for root in report["roots"]:
                name = root["path"]
                if root["state"] == "ready":
                    complete[name] = root
                    continue
                saved = self._complete.get(name)
                if saved is not None:
                    complete[name] = saved
                if root["state"] == "walking":
                    root["folders"] = saved["folders"] if saved is not None else {
                        folder: {"bytes": 0, "measured_at": None} for folder in root["folders"]
                    }
            self._complete = complete
            self._save_cache(path, report["updated_at"], complete)
        return report


def _report_path(settings: conf.ConfigRead) -> Path:
    return Path(os.path.expanduser(settings.text("tonnage_file")))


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
    request: RewalkRequest = {"updated_at": report["updated_at"], "roots": targets, "failures": failures}
    if "publication_ns" in report:
        request["publication_ns"] = report["publication_ns"]
    return request


def main(argv: Sequence[str] | None = None) -> int:
    from scripts.disks import capacity

    _ = argparse.ArgumentParser(description="Publish drive capacity.").parse_args(argv)
    _ = capacity.publish(conf.read("disks"), force=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
