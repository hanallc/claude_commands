"""Migrate stored run words for List 527 while readers accept both forms."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
import fcntl
from heapq import merge
from itertools import batched
import json
import mmap
import os
from pathlib import Path
import re
from shutil import which
import stat
import subprocess
import sys
from typing import BinaryIO, cast

from scripts.aws_target.ledger import LAUNCH_JOURNAL_LOCK
from scripts.build_queue import progress_profile, step_estimator
from scripts.build_targets import target_config
from scripts.buildlog import index, record, store, sync
from scripts.lib import build_folders
from scripts.lib.atomic_file import sync_folder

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
STAGING_SUFFIX = ".gate-word-migration.tmp"
AWS_LAUNCH_LOG = "cloud-gate-launches.jsonl"
AWS_COST_LEDGER = "cost-ledger.json"
ADMISSION_SNAPSHOTS = ("state.json", "view.json", "queue.json", "queue_priority.json")
ADMISSION_SIDECARS = ("*.reservation", "*.waiting", "*.token-wait")
PEAK_JOURNAL = "anon_peaks.jsonl"
ADMISSION_JOURNALS = (PEAK_JOURNAL, "queue_times.jsonl", "mac_grants.jsonl")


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
            raise ValueError(f"A writer holds {path}. Try again when the lock is free.") from error
        yield


@contextmanager
def locked_log(path: Path, *, dry_run: bool) -> Generator[BinaryIO | None]:
    check_path(path)
    try:
        source = path.open("rb")
    except FileNotFoundError:
        yield None
        return
    with source:
        try:
            fcntl.flock(source, (fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if not dry_run or path.name != PEAK_JOURNAL:
                raise ValueError(f"A writer holds {path}. Try again when the lock is free.") from error
            print(f"A writer holds {path}. The dry run skips its journal count.", file=sys.stderr)
            yield None
        else:
            yield source


@contextmanager
def staged_replacement(path: Path, mode: int) -> Generator[BinaryIO]:
    """Publish a complete file while the caller holds its writer locks."""
    temporary = path.with_name(f".{path.name}{STAGING_SUFFIX}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            yield output
            output.flush()
            os.fchmod(output.fileno(), stat.S_IMODE(mode))
            os.fsync(output.fileno())
        os.replace(temporary, path)
        sync_folder(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def remove_stale_stages(root: Path, patterns: Sequence[str], *, logs: bool = False) -> None:
    """Remove migration files while the caller holds the store locks."""
    for pattern in patterns:
        target = Path(pattern)
        stage = target.with_name(f".{target.name}{STAGING_SUFFIX}")
        for temporary in root.glob(str(stage)):
            check_path(temporary)
            if logs:
                source = temporary.with_name(temporary.name[1:-len(STAGING_SUFFIX)])
                with locked_log(source, dry_run=False):
                    temporary.unlink(missing_ok=True)
            else:
                temporary.unlink(missing_ok=True)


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
        with staged_replacement(path, path.stat().st_mode) as output:
            _ = output.write((json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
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


def copy_span(output: BinaryIO, source: mmap.mmap, start: int, end: int) -> None:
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

    with locked_log(path, dry_run=dry_run) as source, ExitStack() as cleanup:
        if source is None:
            return 0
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
                output = cleanup.enter_context(staged_replacement(path, info.st_mode))
            copy_span(output, data, copied, start)
            _ = output.write(updated)
            copied = end
        if output is not None:
            copy_span(output, data, copied, info.st_size)
    return count


def profile_parts(row: dict[str, object], host: str) -> tuple[object, ...] | None:
    step = row.get("step")
    if not isinstance(step, str):
        return None
    saved_host = row.get("host") or host
    if step in (OLD_GATE, WORDS[OLD_GATE]):
        return (saved_host, step, row.get("shape", "tests"))
    if not isinstance(row.get("repo"), str):
        return None
    width = row.get("test_threads")
    if isinstance(tagged := row.get("test_width"), dict):
        width = cast(dict[str, object], tagged).get("threads")
    return (saved_host, row.get("repo_identity") or row["repo"], step,
            row.get("shape", ""), row.get("test_scope", "full"), row.get("package", ""),
            sorted(step_estimator.history_arguments(row.get("filters"))), width if type(width) is int else "unknown")


def profile_source_rows(admission: Path, *, dry_run: bool) -> Iterator[dict[str, object]]:
    for source in (admission / "state.json", *sorted(admission.glob("*.reservation"))):
        check_path(source)
        try:
            data = source.read_bytes()
        except FileNotFoundError:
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
    peaks = admission / PEAK_JOURNAL
    check_path(peaks)
    try:
        yield from store.streamed_rows(peaks, blocking=not dry_run)
    except BlockingIOError:
        if not dry_run:
            raise
        print(f"A writer holds {peaks}. The dry run skips peak history for the profile count.", file=sys.stderr)


def profile_directories(admission: Path, host: str,
                        saved_keys: Sequence[tuple[object, ...]], *, dry_run: bool) -> tuple[dict[str, str], set[str]]:
    """Find renamed and current hashes from the recorded keys."""
    key = progress_profile.profile_key
    pairs = {key((host, OLD_GATE, shape)): key((host, WORDS[OLD_GATE], shape)) for shape in ("tests", "types")}
    current: set[str] = set()
    for row in profile_source_rows(admission, dry_run=dry_run):
        parts = profile_parts(row, host)
        if parts is None:
            continue
        if row["step"] == OLD_GATE:
            pairs[key(parts)] = key((parts[0], WORDS[OLD_GATE], parts[2]))
        elif row["step"] == OLD_AFFECTED:
            pairs[key(parts)] = key((*parts[:2], WORDS[OLD_AFFECTED], *parts[3:]))
        else:
            current.add(key(parts))
    for parts in saved_keys:
        pairs[key(parts)] = key((*parts[:2], WORDS[OLD_AFFECTED], *parts[3:]))
    return pairs, current | set(pairs.values())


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
                     dry_run: bool) -> tuple[int, list[str]]:
    folder = admission / "progress_profiles"
    check_path(folder)
    if not folder.is_dir():
        return 0, []
    count = 0
    pairs, current = profile_directories(admission, host, saved_keys, dry_run=dry_run)
    for old, new in pairs.items():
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
    unidentified: list[str] = []
    for path in sorted(folder.iterdir()):
        if (path.name not in current and path.name not in pairs and re.fullmatch("[0-9a-f]{64}", path.name)
                and path.is_dir() and not path.is_symlink()
                and any(entry.suffix in (".json", ".active") and entry.is_file() for entry in path.iterdir())):
            unidentified.append(path.name)
    return count, unidentified


def retained_gate_folders(root: Path, parents: Sequence[Path], gate_root: Path) -> dict[Path, Path]:
    trees = {root / name: root / name for name in (build_folders.GATE_TEST_RUNS_NAME, build_folders.TEST_RUNS_NAME)}
    candidates = set(parents)
    if root == LIVE_ROOT.resolve():
        temporary = {gate_root, Path("/tmp").resolve()}
        temporary.update(Path(value).resolve() for name in ("TMPDIR", "TEMP", "TMP") if (value := os.environ.get(name)))
        candidates.update(temporary)
        build = build_folders.build_root().resolve()
        trees[build / build_folders.TEST_RUNS_NAME] = build
    suite_prefixes = ("mg-", "g-", "t-", f"{OLD_GATE}-", f"{OLD_AFFECTED}-", "gate-", "test-affected-")
    for parent in sorted(candidates, key=lambda path: (len(path.parts), path)):
        if parent.is_dir() and parent.resolve() == parent:
            _ = trees.setdefault(parent / build_folders.GATE_TEST_RUNS_NAME, parent)
            for path in parent.iterdir():
                if (path.name != build_folders.GATE_TEST_RUNS_NAME and path.name.startswith(suite_prefixes)
                        and path.is_dir() and not path.is_symlink()):
                    _ = trees.setdefault(path, parent)
    folders: dict[Path, Path] = {}
    for tree, boundary in sorted(trees.items(), key=lambda item: (len(item[1].parts), item[0])):
        if tree.resolve() == tree:
            for parent, dirs, _ in os.walk(tree):
                if Path(parent).name.startswith("mg-") and OLD_FIXTURE_FOLDER in dirs:
                    folder = Path(parent) / OLD_FIXTURE_FOLDER
                    if folder.is_dir() and folder.resolve() == folder:
                        _ = folders.setdefault(folder, gate_root if folder.is_relative_to(gate_root) else boundary)
    return folders


def migrate_gate_folders(root: Path, parents: Sequence[Path], *, dry_run: bool) -> int:
    gate_root = build_folders.configured_gate_root().resolve()
    folders = retained_gate_folders(root, parents, gate_root)
    ordered = sorted(folders, key=lambda path: (-len(path.parts), path))
    for path in ordered:
        target = path.with_name("gate-tests")
        check_path(target)
        if target.exists():
            raise ValueError(f"Move the retained fixtures out of {target} before migration.")
    if not dry_run:
        from scripts.lib.session_move import rename_exclusive

        for path in ordered:
            target = path.with_name("gate-tests")
            boundary = folders[path]
            with build_folders.authorized_removal_parent(path, root=boundary) as parent:
                managed_gate = gate_root if path.is_relative_to(gate_root) else None
                run = build_folders.active_test_run_folder()
                if managed_gate is None and run is not None and boundary.is_relative_to(run):
                    names = tuple(build_folders.PublicationName(boundary, parent.canonical(name))
                                  for name in (path, target))
                    publication = build_folders.fixture_publications(boundary)
                else:
                    names = build_folders.removal_publication_names(parent, path, target, gate=managed_gate)
                    if managed_gate is None and boundary != parent.build_root:
                        names = tuple(name for name in names if name.root != parent.build_root)
                    publication = (build_folders.host_publications() if boundary == gate_root
                                   and any(name.root == gate_root for name in names) else nullcontext())
                with publication, build_folders.hold_publication_names(names, extend=True):
                    parent.recheck(path)
                    if parent.contains(target.name):
                        raise ValueError(f"Move the retained fixtures out of {target} before migration.")
                    if not stat.S_ISDIR(parent.check_entry(path.name).st_mode):
                        raise ValueError(f"{path}: the retained fixture folder changed")
                    rename_exclusive(parent.directory, path.name, parent.directory, target.name)
    return len(folders)


def migrate(root: Path, *, dry_run: bool, host: str, gate_parents: Sequence[Path] = (),
            profile_keys: Sequence[tuple[object, ...]] = (),
            report: Callable[[str, int], None] | None = None) -> list[str]:
    buildlog = root / "buildlog"
    admission = buildlog / "admission"
    live = root == LIVE_ROOT.resolve()
    if live:
        configured = os.environ.get("BUILD_TARGETS_STATE_DIR")
        if configured and not Path(configured).expanduser().is_absolute():
            raise ValueError("Set BUILD_TARGETS_STATE_DIR to the absolute path used by the queue service.")
        aws = target_config.ssh_target_state_directory("aws").resolve()
    else:
        aws = root / "build-targets" / "aws"
        check_path(aws)

    def count(name: str, records: int) -> None:
        if report is not None:
            report(name, records)

    if live and not dry_run:
        launch_log = aws / AWS_LAUNCH_LOG
        check_path(launch_log)
        rewritten = 0
        if launch_log.exists() or launch_log.with_name(f".{launch_log.name}{STAGING_SUFFIX}").exists():
            with writer_lock(aws / LAUNCH_JOURNAL_LOCK):
                remove_stale_stages(aws, (AWS_LAUNCH_LOG,), logs=True)
                rewritten = migrate_log(launch_log, MODE_FIELD | STEP_FIELDS, dry_run=False)
        count("AWS launch log", rewritten)
        return []

    for folder in (buildlog, admission):
        check_path(folder)
    pending_steps = buildlog / "pending-steps"
    with ExitStack() as locks:
        if not dry_run:
            for path in (admission / "lock", aws / "cost-ledger.lock", aws / LAUNCH_JOURNAL_LOCK, buildlog / sync.LOCK_NAME,
                         buildlog / record.LAUNCH_LOCK_NAME, buildlog / index.LOCK_NAME):
                if path.parent.is_dir():
                    _ = locks.enter_context(writer_lock(path))
            remove_stale_stages(aws, (AWS_COST_LEDGER,))
            remove_stale_stages(aws, (AWS_LAUNCH_LOG,), logs=True)
            remove_stale_stages(admission, (*ADMISSION_SNAPSHOTS, *ADMISSION_SIDECARS))
            remove_stale_stages(admission, ADMISSION_JOURNALS, logs=True)
            remove_stale_stages(pending_steps, ("*.json",))
            remove_stale_stages(buildlog, (MONTH_LOG,), logs=True)
        count("AWS launch log", migrate_log(aws / AWS_LAUNCH_LOG, MODE_FIELD | STEP_FIELDS, dry_run=dry_run))
        count("AWS cost ledger", migrate_document(aws / AWS_COST_LEDGER, ledger_modes, dry_run=dry_run))
        count("AWS charge files", 0)
        profiles, unidentified = migrate_profiles(admission, host, profile_keys, dry_run=dry_run)
        count("Admission progress profiles", profiles)
        snapshots = [admission / name for name in ADMISSION_SNAPSHOTS]
        sidecars = sorted(path for pattern in ADMISSION_SIDECARS for path in admission.glob(pattern))
        count("Admission snapshots and sidecars", sum(
            bool(migrate_document(path, step_fields, dry_run=dry_run)) for path in (*snapshots, *sidecars)))
        journals = [admission / name for name in ADMISSION_JOURNALS]
        count("Admission journals", sum(migrate_log(path, STEP_FIELDS, dry_run=dry_run) for path in journals))
        pending = sorted(pending_steps.glob("*.json"))
        count("Pending buildlog steps", sum(bool(migrate_document(path, step_fields, dry_run=dry_run))
                                           for path in pending))
        count("Retained gate fixture folders", migrate_gate_folders(root, gate_parents, dry_run=dry_run))
        count("Buildlog call and step history", sum(migrate_log(path, STEP_FIELDS, dry_run=dry_run)
                                                    for path in month_log_candidates(buildlog)))
    return unidentified


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("root", type=Path,
                            help="Use the live state root for the AWS launch log or a private state copy for all stores")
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
        live = root == LIVE_ROOT.resolve()
        if not live and not any((root / name).is_dir() for name in ("buildlog", "build-targets")):
            raise ValueError(f"No buildlog or build-targets folder in {root}.")
        dry_run = cast(bool, args.dry_run)
        key_file = cast(Path | None, args.profile_keys)
        action = ("found" if live else "would rewrite") if dry_run else "rewrote"

        def report(name: str, count: int) -> None:
            print(f"{name}: {action} {count} records", flush=True)

        hashes = migrate(root, dry_run=dry_run, host=cast(str, args.host),
                         gate_parents=[path.expanduser().absolute() for path in cast(list[Path], args.gate_parent)],
                         profile_keys=read_profile_keys(key_file) if key_file is not None else (), report=report)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Gate word migration refused: {error}", file=sys.stderr)
        return 1
    if dry_run or not live:
        print(f"Unidentified profile hashes: {len(hashes)}")
        for profile_hash in hashes:
            print(profile_hash)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
