"""Migrate the stored run words for List 527 before deploying the readers."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import ExitStack, contextmanager
import fcntl
from heapq import merge
from itertools import batched, chain
import json
import mmap
import os
from pathlib import Path
import re
from shutil import which
import stat
import subprocess
import sys
import tempfile
from typing import IO, cast

from scripts.aws_target.ledger import LAUNCH_JOURNAL_LOCK
from scripts.build_queue import progress_profile, step_estimator
from scripts.buildlog import index, record, store, sync
from scripts.lib import build_folders
from scripts.lib.atomic_file import sync_folder, write_text_atomic

WORDS = {"merge-gate": "gate", "targeted-test": "test-affected"}
OLD_GATE, OLD_AFFECTED = WORDS
STEP_FIELDS = frozenset({"step", "first_step", "failed_step"})
MODE_FIELD = frozenset({"mode"})
JSON_STRING = rb'"(?:[^"\\]|\\.)*"'
STRING_FIELD = re.compile(rb"(" + JSON_STRING + rb")(\s*:\s*(" + JSON_STRING + rb"))?")
RAW_WORDS = tuple(word.encode() for word in WORDS)
LOG_TOKENS = tuple(token for word in WORDS for token in (f'"{word}"', f"{word}\\t", f"{word}\\u0009"))
STEP_KEY_FIELDS = frozenset({"first_step", "failed_step"})
LIVE_ROOT = Path.home() / ".local" / "state"
MONTH_LOG = "*/[0-9][0-9][0-9][0-9]-[0-9][0-9].jsonl"
OLD_FIXTURE_FOLDER = f"{OLD_GATE}-tests"
SCAN_CHUNK = 4 * 1024 * 1024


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
    return any(word in data for word in RAW_WORDS)


def renamed(field: str, value: object) -> object:
    if not isinstance(value, str):
        return value
    if field in STEP_KEY_FIELDS:
        parts = value.split("\t", 2)
        if len(parts) == 3 and parts[1] in WORDS:
            parts[1] = WORDS[parts[1]]
            return "\t".join(parts)
    return WORDS.get(value, value)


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
        replacement = renamed(key, item) if key in fields else item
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
        new = renamed("mode", mode)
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


def offsets(data: bytes, word: bytes) -> Iterator[int]:
    offset = data.find(word)
    while offset != -1:
        yield offset
        offset = data.find(word, offset + len(word))


def matching_lines(source: mmap.mmap) -> Generator[tuple[int, int]]:
    end = 0
    overlap = max(map(len, RAW_WORDS)) - 1
    for base in range(0, len(source), SCAN_CHUNK):
        if end >= base + SCAN_CHUNK:
            continue
        chunk = source[base:base + SCAN_CHUNK + overlap]
        for hit in merge(*(offsets(chunk, word) for word in RAW_WORDS)):
            if hit >= SCAN_CHUNK:
                break
            offset = base + hit
            if offset < end:
                continue
            previous_newline = source.rfind(b"\n", end, offset)
            start = previous_newline + 1 if previous_newline != -1 else end
            end = source.find(b"\n", offset) + 1
            if not end:
                return
            yield start, end


def copy_span(output: IO[bytes], source: mmap.mmap, start: int, end: int) -> None:
    chunk = 1024 * 1024
    for offset in range(start, end, chunk):
        _ = output.write(source[offset:min(end, offset + chunk)])


def month_log_candidates(root: Path) -> Iterator[Path]:
    paths = sorted(root.glob(MONTH_LOG))
    for path in paths:
        check_path(path)
    search = which("rg")
    if search is None:
        yield from paths
        return
    command = [search, "--no-config", "--text", "--files-with-matches", "--null", "--fixed-strings",
               "--threads", "1"]
    for token in LOG_TOKENS:
        command.extend(("-e", token))
    for batch in batched(paths, 256):
        found = subprocess.run([*command, "--", *batch], capture_output=True)
        if found.returncode not in (0, 1):
            raise ValueError(f"Buildlog scan failed: {os.fsdecode(found.stderr).strip()}")
        yield from (Path(os.fsdecode(path)) for path in found.stdout.split(b"\0") if path)


def migrate_log(path: Path, fields: frozenset[str], *, dry_run: bool) -> int:
    """Keep byte offsets and leave unrelated rows and incomplete tails intact."""
    check_path(path)
    keys = {json.dumps(key).encode(): key for key in fields}

    def rewrite(match: re.Match[bytes]) -> bytes:
        value = match[3]
        key = keys.get(match[1])
        if key is None or value is None or not has_old_word(value):
            return match[0]
        original = cast(str, json.loads(value))
        new = renamed(key, original)
        if new == original:
            return match[0]
        replacement = json.dumps(new, ensure_ascii=False).encode()
        if len(replacement) > len(value):
            raise ValueError(f"{path}: the replacement must preserve row offsets.")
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
            try:
                updated = STRING_FIELD.sub(rewrite, line)
                if updated == line:
                    continue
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


def affected_profile_parts(row: dict[str, object], host: str) -> tuple[object, ...] | None:
    if row.get("step") != OLD_AFFECTED or not isinstance(row.get("repo"), str):
        return None
    width = row.get("test_threads")
    if isinstance(tagged := row.get("test_width"), dict):
        width = cast(dict[str, object], tagged).get("threads")
    return (row.get("host", host), row.get("repo_identity") or row["repo"], OLD_AFFECTED,
            row.get("shape", ""), row.get("test_scope", "full"), row.get("package", ""),
            sorted(step_estimator.history_arguments(row.get("filters"))), width if type(width) is int else "unknown")


def profile_source_rows(admission: Path) -> Iterator[dict[str, object]]:
    for source in (admission / "state.json", *sorted(admission.glob("*.reservation"))):
        check_path(source)
        try:
            data = source.read_bytes()
        except FileNotFoundError:
            continue
        if not has_old_word(data):
            continue
        raw = cast(object, json.loads(data))
        if not isinstance(raw, dict):
            raise ValueError(f"{source}: expected a reservation or a state object.")
        row = cast(dict[str, object], raw)
        if source.name == "state.json":
            reservations = row.get("reservations", {})
            if not isinstance(reservations, dict):
                raise ValueError(f"{source}: expected a reservations object.")
            for value in cast(dict[str, object], reservations).values():
                if isinstance(value, dict):
                    yield cast(dict[str, object], value)
        else:
            yield row
    peaks = admission / "anon_peaks.jsonl"
    check_path(peaks)
    if peaks.is_file():
        with peaks.open("rb") as source:
            fcntl.flock(source, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if os.fstat(source.fileno()).st_size:
                with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    for start, end in matching_lines(data):
                        row = cast(object, json.loads(data[start:end]))
                        if isinstance(row, dict):
                            yield cast(dict[str, object], row)


def profile_directories(admission: Path, host: str,
                        saved_keys: Sequence[tuple[object, ...]]) -> dict[str, str]:
    """Find the old profile keys from the original reservation identities."""
    key = progress_profile.profile_key
    pairs = {key((host, OLD_GATE, shape)): key((host, WORDS[OLD_GATE], shape)) for shape in ("tests", "types")}
    observed = (parts for row in profile_source_rows(admission)
                if (parts := affected_profile_parts(row, host)) is not None)
    for parts in chain(observed, saved_keys):
        pairs[key(parts)] = key((*parts[:2], WORDS[OLD_AFFECTED], *parts[3:]))
    return pairs


def read_profile_keys(path: Path) -> list[tuple[object, ...]]:
    raw = cast(object, json.loads(path.read_bytes()))
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected a list of affected-test profile keys.")
    keys: list[tuple[object, ...]] = []
    for item in cast(list[object], raw):
        if not isinstance(item, list):
            raise ValueError(f"{path}: invalid affected-test profile key.")
        parts = cast(list[object], item)
        if len(parts) != 8:
            raise ValueError(f"{path}: invalid affected-test profile key.")
        filters, width = parts[-2:]
        if (parts[2] != OLD_AFFECTED or not all(isinstance(value, str) for value in parts[:6])
                or not isinstance(filters, list)
                or not all(isinstance(value, str) for value in cast(list[object], filters))
                or (type(width) is not int and width != "unknown")):
            raise ValueError(f"{path}: invalid affected-test profile key.")
        keys.append(tuple(parts))
    return keys


def migrate_profiles(admission: Path, host: str, saved_keys: Sequence[tuple[object, ...]], *,
                     dry_run: bool) -> int:
    folder = admission / "progress_profiles"
    check_path(folder)
    if not folder.is_dir():
        return 0
    count = 0
    for old, new in profile_directories(admission, host, saved_keys).items():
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


def retained_gate_folders(root: Path, parents: Sequence[Path]) -> set[Path]:
    candidates = {root / build_folders.GATE_TEST_RUNS_NAME}
    trees = {root / build_folders.TEST_RUNS_NAME}
    if root == LIVE_ROOT.resolve():
        temporary = {build_folders.configured_gate_root().resolve(), Path("/tmp").resolve()}
        temporary.update(Path(value).resolve() for name in ("TMPDIR", "TEMP", "TMP") if (value := os.environ.get(name)))
        candidates.update(temporary)
        candidates.update(path / build_folders.GATE_TEST_RUNS_NAME for path in temporary)
        trees.add(build_folders.build_root().resolve() / build_folders.TEST_RUNS_NAME)
    folders: set[Path] = set()
    for parent in {*candidates, *parents}:
        folders.update(parent.glob(f"mg-*/{OLD_FIXTURE_FOLDER}"))
    for tree in trees:
        if tree.resolve() == tree:
            for parent, dirs, _ in os.walk(tree):
                runs = [name for name in dirs if name.startswith("mg-")]
                folders.update(Path(parent) / name / OLD_FIXTURE_FOLDER for name in runs)
                dirs[:] = [name for name in dirs if name not in runs]
    return {path for path in folders if path.is_dir() and path.resolve() == path}


def migrate_gate_folders(root: Path, parents: Sequence[Path], *, dry_run: bool) -> int:
    folders = sorted(retained_gate_folders(root, parents))
    for path in folders:
        target = path.with_name("gate-tests")
        check_path(target)
        if target.exists():
            raise ValueError(f"Move the retained fixtures out of {target} before migration.")
    if not dry_run:
        for path in folders:
            _ = path.rename(path.with_name("gate-tests"))
            sync_folder(path.parent)
    return len(folders)


def migrate(root: Path, *, dry_run: bool, host: str, gate_parents: Sequence[Path] = (),
            profile_keys: Sequence[tuple[object, ...]] = (),
            report: Callable[[str, int], None] | None = None) -> dict[str, int]:
    buildlog = root / "buildlog"
    admission = buildlog / "admission"
    aws = root / "build-targets" / "aws"
    for folder in (buildlog, admission, aws):
        check_path(folder)
    if root == LIVE_ROOT.resolve() and not dry_run and sys.platform.startswith("linux"):
        require_stopped("build-admission.service", "build-admission.socket")
        require_stopped("aws-target.service", "buildlog.service", "buildlog.timer", user=True)
    counts: dict[str, int] = {}

    def count(name: str, records: int) -> None:
        counts[name] = records
        if report is not None:
            report(name, records)

    with ExitStack() as locks:
        if not dry_run:
            for path in (admission / "lock", aws / "cost-ledger.lock", aws / LAUNCH_JOURNAL_LOCK, buildlog / sync.LOCK_NAME,
                         buildlog / record.LAUNCH_LOCK_NAME, buildlog / index.LOCK_NAME):
                if path.parent.is_dir():
                    _ = locks.enter_context(writer_lock(path))
        count("AWS launch log", migrate_log(aws / "cloud-gate-launches.jsonl", MODE_FIELD | STEP_FIELDS, dry_run=dry_run))
        count("AWS cost ledger", migrate_document(aws / "cost-ledger.json", ledger_modes, dry_run=dry_run))
        count("AWS charge files", 0)
        count("Admission progress profiles", migrate_profiles(admission, host, profile_keys, dry_run=dry_run))
        snapshots = [admission / name for name in ("state.json", "view.json", "queue.json", "queue_priority.json")]
        sidecars = sorted(path for pattern in ("*.reservation", "*.waiting", "*.token-wait")
                          for path in admission.glob(pattern))
        count("Admission snapshots and sidecars", sum(
            bool(migrate_document(path, step_fields, dry_run=dry_run)) for path in (*snapshots, *sidecars)))
        journals = [admission / name for name in ("anon_peaks.jsonl", "queue_times.jsonl", "mac_grants.jsonl")]
        count("Admission journals", sum(migrate_log(path, STEP_FIELDS, dry_run=dry_run) for path in journals))
        pending = sorted((buildlog / "pending-steps").glob("*.json"))
        count("Pending buildlog steps", sum(bool(migrate_document(path, step_fields, dry_run=dry_run))
                                           for path in pending))
        count("Retained gate fixture folders", migrate_gate_folders(root, gate_parents, dry_run=dry_run))
        count("Buildlog call and step history", sum(migrate_log(path, STEP_FIELDS, dry_run=dry_run)
                                                    for path in month_log_candidates(buildlog)))
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("root", type=Path, help="State root with buildlog and build-targets folders")
    _ = parser.add_argument("--dry-run", action="store_true", help="Count records without writing files")
    _ = parser.add_argument("--host", default=store.host_name(), help="Host name in the copied admission profiles")
    _ = parser.add_argument("--gate-parent", action="append", type=Path, default=[],
                            help="Add a folder that contains mg-* test runs")
    _ = parser.add_argument("--profile-keys", type=Path, help="JSON list of saved affected-test profile keys")
    args = parser.parse_args()
    try:
        root = cast(Path, args.root).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"The state root must be a folder: {root}")
        if not any((root / name).is_dir() for name in ("buildlog", "build-targets")):
            raise ValueError(f"No buildlog or build-targets folder in {root}.")
        dry_run = cast(bool, args.dry_run)
        key_file = cast(Path | None, args.profile_keys)
        action = "would rewrite" if dry_run else "rewrote"

        def report(name: str, count: int) -> None:
            print(f"{name}: {action} {count} records", flush=True)

        _ = migrate(root, dry_run=dry_run, host=cast(str, args.host),
                    gate_parents=[path.expanduser().absolute() for path in cast(list[Path], args.gate_parent)],
                    profile_keys=read_profile_keys(key_file) if key_file is not None else (), report=report)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Gate word migration refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
