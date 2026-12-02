"""Migrate the stored run words for List 527 before deploying the readers."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
import fcntl
from heapq import merge
import json
import mmap
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import IO, cast

from scripts.build_queue import progress_profile, step_estimator
from scripts.buildlog import index, store
from scripts.lib.atomic_file import sync_folder, write_text_atomic

WORDS = {"merge-gate": "gate", "targeted-test": "test-affected"}
OLD_GATE, OLD_AFFECTED = WORDS
STEP_FIELDS = frozenset({"step", "first_step", "failed_step"})
MODE_FIELD = frozenset({"mode"})
JSON_STRING = rb'"(?:[^"\\]|\\.)*"'
STRING_FIELD = re.compile(rb"(" + JSON_STRING + rb")(\s*:\s*(" + JSON_STRING + rb"))?")
OLD_TOKENS = {json.dumps(old).encode(): json.dumps(new).encode() for old, new in WORDS.items()}
LIVE_ROOT = Path.home() / ".local" / "state"
MONTH_LOG = "*/[0-9][0-9][0-9][0-9]-[0-9][0-9].jsonl"


def require_stopped(*units: str, user: bool = False) -> None:
    command = ["systemctl", *(["--user"] if user else []), "show", "--property=ActiveState", "--value", *units]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
    states = result.stdout.split()
    if len(states) != len(units) or any(state not in ("inactive", "failed") for state in states):
        raise ValueError(f"Stop {' '.join(units)} before migration.")


def check_path(path: Path) -> None:
    if path.resolve() != path:
        raise ValueError(f"Use a regular path for migration: {path}")


@contextmanager
def writer_lock(path: Path) -> Generator[None]:
    check_path(path)
    with path.open("a+b") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"A writer holds {path}. Stop the writer before migration.") from error
        yield


def has_old_word(data: bytes) -> bool:
    return any(token in data for token in OLD_TOKENS)


def renamed(value: object) -> object:
    return WORDS.get(value, value) if isinstance(value, str) else value


def step_fields(value: object) -> int:
    """Change the step fields in one record or a saved queue snapshot."""
    if isinstance(value, list):
        return sum(step_fields(item) for item in cast(list[object], value))
    if not isinstance(value, dict):
        return 0
    record = cast(dict[str, object], value)
    fields = STEP_FIELDS
    if record.get("kind") == "EndedStepIdentity" and record.get("source") in ("step", "script"):
        fields = fields | {"name"}
    count = 0
    for key, item in record.items():
        replacement = renamed(item) if key in fields else item
        if replacement != item:
            record[key] = replacement
            count += 1
        elif isinstance(item, (dict, list)):
            count += step_fields(cast(object, item))
    return count


def ledger_modes(value: object) -> int:
    if not isinstance(value, dict):
        raise ValueError("The cost ledger must contain an object.")
    rows = cast(dict[str, object], value).get("gate_reservations", [])
    if not isinstance(rows, list):
        raise ValueError("The cost ledger must contain a list of gate reservations.")
    count = 0
    for item in cast(list[object], rows):
        if not isinstance(item, dict):
            raise ValueError("A gate reservation must contain an object.")
        row = cast(dict[str, object], item)
        mode = row.get("mode")
        new = renamed(mode)
        if new != mode:
            row["mode"] = new
            count += 1
    return count


def migrate_document(path: Path, change: Callable[[object], int], *, dry_run: bool) -> int:
    check_path(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return 0
    if not has_old_word(data):
        return 0
    try:
        document = cast(object, json.loads(data))
        count = change(document)
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    if count and not dry_run:
        write_text_atomic(path, json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n")
    return count


def token_offsets(source: mmap.mmap, token: bytes) -> Generator[int]:
    offset = source.find(token)
    while offset != -1:
        yield offset
        offset = source.find(token, offset + len(token))


def matching_lines(source: mmap.mmap) -> Generator[tuple[int, int]]:
    end = 0
    for offset in merge(*(token_offsets(source, token) for token in OLD_TOKENS)):
        if offset < end:
            continue
        previous_newline = source.rfind(b"\n", end, offset)
        start = previous_newline + 1 if previous_newline != -1 else end
        end = source.find(b"\n", offset) + 1
        if not end:
            break
        yield start, end


def copy_span(output: IO[bytes], source: mmap.mmap, start: int, end: int) -> None:
    chunk = 1024 * 1024
    for offset in range(start, end, chunk):
        _ = output.write(source[offset:min(end, offset + chunk)])


def migrate_log(path: Path, fields: frozenset[str], *, dry_run: bool) -> int:
    """Keep byte offsets and leave unrelated rows and incomplete tails intact."""
    check_path(path)
    keys = frozenset(json.dumps(key).encode() for key in fields)

    def rewrite(match: re.Match[bytes]) -> bytes:
        value = match[3]
        if match[1] not in keys or value not in OLD_TOKENS:
            return match[0]
        replacement = OLD_TOKENS[value]
        return match[0][:-len(value)] + replacement.ljust(len(value))

    try:
        source = path.open("rb")
    except FileNotFoundError:
        return 0
    with source, ExitStack() as cleanup:
        try:
            fcntl.flock(source, (fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"A writer holds {path}. Stop the writer before migration.") from error
        info = os.fstat(source.fileno())
        if not info.st_size:
            return 0
        data = cleanup.enter_context(mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ))
        count = 0
        output = None
        copied = 0
        for start, end in matching_lines(data):
            line = data[start:end]
            updated = STRING_FIELD.sub(rewrite, line)
            if updated == line:
                continue
            try:
                _ = cast(object, json.loads(line))
            except ValueError as error:
                raise ValueError(f"{path} at byte {start}: {error}") from error
            count += 1
            if dry_run:
                continue
            if output is None:
                output = cleanup.enter_context(tempfile.NamedTemporaryFile(
                    dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False))
                _ = cleanup.callback(Path(output.name).unlink, missing_ok=True)
            copy_span(output.file, data, copied, start)
            _ = output.write(updated)
            copied = end
        if output is not None:
            copy_span(output.file, data, copied, info.st_size)
            os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode))
            output.flush()
            os.fsync(output.fileno())
            os.replace(output.name, path)
            sync_folder(path.parent)
    return count


def profile_directories(admission: Path, host: str) -> dict[str, str]:
    """Recover the old profile keys from the host and its saved peak records."""
    key = progress_profile.profile_key
    pairs = {key((host, OLD_GATE, shape)): key((host, WORDS[OLD_GATE], shape)) for shape in ("tests", "types")}
    peaks = admission / "anon_peaks.jsonl"
    check_path(peaks)
    if peaks.is_file():
        for row in store.locked_rows(peaks):
            if row.get("step") != OLD_AFFECTED or not isinstance(row.get("repo"), str):
                continue
            width = row.get("test_threads")
            parts = (row.get("shape", ""), row.get("test_scope", "full"), row.get("package", ""),
                     sorted(step_estimator.history_arguments(row.get("filters"))),
                     width if type(width) is int else "unknown")
            identity = row.get("host", host), row.get("repo_identity") or row["repo"]
            pairs[key((*identity, OLD_AFFECTED, *parts))] = key((*identity, WORDS[OLD_AFFECTED], *parts))
    return pairs


def migrate_profiles(admission: Path, host: str, *, dry_run: bool) -> int:
    folder = admission / "progress_profiles"
    check_path(folder)
    count = 0
    for old, new in profile_directories(admission, host).items():
        source, destination = folder / old, folder / new
        check_path(source)
        check_path(destination)
        for path in sorted(source.iterdir()) if source.is_dir() else ():
            if path.suffix not in (".json", ".active"):
                continue
            target = destination / path.name
            check_path(path)
            check_path(target)
            if target.exists() and target.read_bytes() != path.read_bytes():
                raise ValueError(f"Different profile records have the same name: {target}")
            if not dry_run:
                destination.mkdir(exist_ok=True)
                os.replace(path, target)
                sync_folder(destination)
                sync_folder(source)
                sync_folder(folder)
            count += 1
    return count


def migrate(root: Path, *, dry_run: bool, host: str) -> dict[str, int]:
    buildlog = root / "buildlog"
    admission = buildlog / "admission"
    aws = root / "build-targets" / "aws"
    for folder in (buildlog, admission, aws):
        check_path(folder)
    if root == LIVE_ROOT.resolve() and not dry_run:
        require_stopped("build-admission.service", "build-admission.socket")
        require_stopped("aws-target.service", "buildlog.service", "buildlog.timer", user=True)
    with ExitStack() as locks:
        if not dry_run:
            for path in (aws / "cost-ledger.lock", buildlog / "sync.lock",
                         buildlog / index.LOCK_NAME, admission / "lock"):
                if path.parent.is_dir():
                    locks.enter_context(writer_lock(path))
        profiles = migrate_profiles(admission, host, dry_run=dry_run)
        snapshots = [admission / name for name in ("state.json", "view.json", "queue.json", "queue_priority.json")]
        sidecars = sorted(path for pattern in ("*.reservation", "*.waiting", "*.token-wait")
                          for path in admission.glob(pattern))
        journals = [admission / name for name in ("anon_peaks.jsonl", "queue_times.jsonl", "mac_grants.jsonl")]
        pending = sorted((buildlog / "pending-steps").glob("*.json"))
        return {
            "AWS launch log": migrate_log(aws / "cloud-gate-launches.jsonl", MODE_FIELD | STEP_FIELDS, dry_run=dry_run),
            "AWS cost ledger": migrate_document(aws / "cost-ledger.json", ledger_modes, dry_run=dry_run),
            "AWS charge files": 0,  # The bills store usage types, amounts, and dates.
            "Admission snapshots and sidecars": sum(
                bool(migrate_document(path, step_fields, dry_run=dry_run)) for path in (*snapshots, *sidecars)),
            "Admission journals": sum(migrate_log(path, STEP_FIELDS, dry_run=dry_run) for path in journals),
            "Admission progress profiles": profiles,
            "Pending buildlog steps": sum(bool(migrate_document(path, step_fields, dry_run=dry_run)) for path in pending),
            "Buildlog call and step history": sum(
                migrate_log(path, STEP_FIELDS, dry_run=dry_run) for path in sorted(buildlog.glob(MONTH_LOG))),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("root", type=Path, help="State root with buildlog and build-targets folders")
    _ = parser.add_argument("--dry-run", action="store_true", help="Count records without writing files")
    _ = parser.add_argument("--host", default=store.host_name(), help="Host name in the copied admission profiles")
    args = parser.parse_args()
    try:
        root = cast(Path, args.root).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"The state root must be a folder: {root}")
        if not any((root / name).is_dir() for name in ("buildlog", "build-targets")):
            raise ValueError(f"No buildlog or build-targets folder in {root}.")
        dry_run = cast(bool, args.dry_run)
        counts = migrate(root, dry_run=dry_run, host=cast(str, args.host))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Gate word migration refused: {error}", file=sys.stderr)
        return 1
    action = "would rewrite" if dry_run else "rewrote"
    for name, count in counts.items():
        print(f"{name}: {action} {count} records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
