#!/usr/bin/env python3
"""Check a small worktree patch, push main, and retain it for blind review."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
import fcntl
import fnmatch
from functools import partial
import hashlib
import json
import locale
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Literal, TypedDict, cast
from uuid import uuid4

from scripts.lib import code_pin

# A push and its check wait for a test machine. All their imports must come from one commit (List 6098).
PINS_CODE = __name__ == "__main__" and not {"--pending", "--mark-reviewed", "--close-restore"} & set(sys.argv)
if PINS_CODE:
    # Exit 1 means a pushed commit, and the start pushes nothing.
    code_pin.record_run_start("fast-track", failed_status=2)

from scripts.lib import build_folders, cancellation, conf, process_supervisor
from scripts.lib.copy_record import CopyError
from scripts.lib.command_locks import COMMAND_LOCKS
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.build_steps import FastTrackGateCommand, fast_track_gate_command
from scripts.lib.process_failure import failure_detail
from scripts.production import staff
from scripts.production.gate_modules import FAST_TRACK_IMPORTS, read_import_paths


CHECK_ENV_EXCLUSIONS = ("PYTHONUNBUFFERED", "REFUSAL_WATCH_INVENTORY", "STAFF_OPERATION_FD")
CHECK_LIMIT_REFUSAL = "over the fast-track time limit; use the normal path"
GATE_CLEANUP_SECONDS = 10
# The command that the Mac runs on natedev for the records of one commit.
RECORDS = "_records"
# The check-gate exit status when the gate run passes the time limit.
CHECK_LIMIT_STATUS = 3


class Refused(Exception):
    """The requested patch must not be pushed."""


class PublishedFailure(Exception):
    """Main contains the fix, but installation or local cleanup needs a retry."""


class CheckFailed(Exception):
    """The check process reported its failure."""


@dataclass(frozen=True)
class FastTrackLimits:
    max_changed_lines: int
    max_files: int
    check_time_limit_seconds: float
    max_push_attempts: int
    refused_paths: tuple[str, ...]


class PushRecord(TypedDict):
    patch_sha256: str
    unit: str
    commit: str
    why: str
    time: str
    review: str
    repo: str
    paths: list[str]
    review_pass: str


class PushIntent(TypedDict):
    record: PushRecord
    worktree_head: str
    worktree_tree: str
    index_tree: str


class PushAttempt(TypedDict):
    restore: PushIntent
    base: str
    production: str
    publication: Literal["prepared", "published", "not_published"]
    restored: bool
    restore_closed: Literal["", "ancestry", "explicit"]
    promoted: bool


@dataclass(frozen=True)
class SelectedPatch:
    """The patch and recovery states selected before any checks."""
    patch: bytes
    worktree_head: str
    worktree_tree: str
    index_tree: str
    recovery_ref_prefix: str


@dataclass(frozen=True)
class FileState:
    mode: str = ""
    content: bytes = b""


@dataclass
class FastTrackArguments(argparse.Namespace):
    """Typed CLI boundary; an empty production name is refused before a push."""
    unit: str = ""
    production: str = ""
    why: str = ""
    pending: bool = False
    mark_reviewed: bool = False
    close_restore: str = ""
    review_pass: str = ""
    commit: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


def limits(settings_read: conf.ConfigRead) -> FastTrackLimits:
    return FastTrackLimits(
        max_changed_lines=settings_read.whole("max_changed_lines"),
        max_files=settings_read.whole("max_files"),
        check_time_limit_seconds=settings_read.number("check_time_limit_seconds"),
        max_push_attempts=settings_read.whole("max_push_attempts"),
        refused_paths=settings_read.words("refused_paths"),
    )


class GitRunner:
    """Run Git commands and retain immutable reads during one recovery pass."""

    def __init__(self) -> None:
        self._cache_objects: bool = False
        self._objects: dict[tuple[Path, tuple[str, ...]], subprocess.CompletedProcess[bytes]] = {}

    @contextmanager
    def reconcile_reads(self) -> Generator[None]:
        self._objects.clear()
        self._cache_objects = True
        try:
            yield
        finally:
            self._cache_objects = False
            self._objects.clear()

    def run_bytes(self, repo: Path, *arguments: str, input: bytes | None = None,
                  environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
        # Always read mutable refs and ancestry again.
        immutable = (len(arguments) == 3 and arguments[:2] == ("cat-file", "-e")
                     and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\^\{commit\}", arguments[2]) is not None)
        cacheable = self._cache_objects and immutable and environment is None and input is None
        key = (repo, arguments)
        if cacheable and key in self._objects:
            return self._objects[key]
        literal_paths = {**(os.environ if environment is None else environment), "GIT_LITERAL_PATHSPECS": "1"}
        result = subprocess.run(["git", "-C", str(repo), *arguments], env=literal_paths,
                                input=input, capture_output=True, check=False, pass_fds=COMMAND_LOCKS.get())
        # A ref write cannot change an object addressed by its full hash.
        # Do not cache failed reads. A later fetch can supply the object.
        if cacheable and result.returncode == 0:
            self._objects[key] = result
        return result

    def run(self, repo: Path, *arguments: str, input: bytes | None = None,
            environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        result = self.run_bytes(repo, *arguments, input=input, environment=environment)
        encoding = "utf-8" if sys.flags.utf8_mode else locale.getencoding()
        stdout = result.stdout.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        stderr = result.stderr.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        return subprocess.CompletedProcess(["git", "-C", str(repo), *arguments], result.returncode, stdout, stderr)

    def git(self, repo: Path, *arguments: str, input: bytes | None = None,
            environment: dict[str, str] | None = None) -> str:
        result = self.run(repo, *arguments, input=input, environment=environment)
        if result.returncode:
            raise Refused(failure_detail(result))
        return result.stdout


def fetch_main(runner: GitRunner, repo: Path, settings_read: conf.ConfigRead) -> None:
    attempts = settings_read.whole("fetch_lock_attempts")
    wait_seconds = settings_read.number("fetch_lock_wait_seconds")
    for attempt in range(attempts):
        result = runner.run(repo, "fetch", "origin", "main")
        if result.returncode == 0:
            return
        if "cannot lock ref" not in result.stderr or attempt + 1 == attempts:
            raise Refused(failure_detail(result))
        time.sleep(wait_seconds)


def selected_paths(repo: Path, names: list[str], config: FastTrackLimits) -> list[str]:
    paths: list[str] = []
    for name in names:
        path = (Path.cwd() / name).absolute()
        try:
            relative = path.relative_to(repo).as_posix()
            _ = path.resolve().relative_to(repo)
        except ValueError as error:
            raise Refused(f"path outside the repo: {name}") from error
        # Lexical traversal and Git pathspec magic must not broaden the request.
        if ".." in Path(relative).parts or relative.startswith(":"):
            raise Refused(f"name a file within the repo: {name}")
        if refused_path(relative, config):
            raise Refused(f"refused path: {relative}")
        if relative not in paths:
            paths.append(relative)
    return paths


def patch_for(runner: GitRunner, repo: Path, paths: list[str]) -> bytes:
    """Use a private index to include new files without changing the director's index."""
    with build_folders.tool_folder("fast-track-index") as temporary:
        environment = {**os.environ, "GIT_INDEX_FILE": str(temporary / "index"),
                       "GIT_LITERAL_PATHSPECS": "1"}
        _ = runner.git(repo, "read-tree", "HEAD", environment=environment)
        # A missing untracked path after a successful restore is an empty patch.
        tracked = set(runner.git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        existing = [p for p in paths if any(t == p or t.startswith(p + "/") for t in tracked) or (repo / p).exists() or (repo / p).is_symlink()]
        if not existing:
            return b""
        _ = runner.git(repo, "add", "--force", "--all", "--", *existing, environment=environment)
        # Git lets GIT_DIFF_OPTS override --unified. Recovery needs the original patch bytes.
        _ = environment.pop("GIT_DIFF_OPTS", None)
        result = runner.run_bytes(
            repo, "-c", "core.quotePath=true", "-c", "diff.suppressBlankEmpty=false",
            "diff", "--cached", "--binary", "--full-index", "--no-renames", "--default-prefix",
            "--no-relative", "--no-color", "--no-ext-diff", "--no-textconv", "-O", os.devnull,
            "--unified=3", "--inter-hunk-context=0", "--diff-algorithm=myers", "--indent-heuristic",
            "--ignore-submodules=none", "--submodule=short", "HEAD", "--", *existing, environment=environment,
        )
        if result.returncode:
            raise Refused(result.stderr.decode(errors="replace"))
        return result.stdout


def patch_counts(runner: GitRunner, repo: Path, patch: bytes) -> list[tuple[str, int, int]]:
    result = runner.run_bytes(repo, "apply", "--numstat", "-z", input=patch)
    if result.returncode:
        raise Refused("cannot count patch lines")
    counts: list[tuple[str, int, int]] = []
    for row in result.stdout.split(b"\0"):
        if not row:
            continue
        added, removed, path = row.split(b"\t", 2)
        if not added.isdigit() or not removed.isdigit():
            raise Refused("max_changed_lines cannot cover a binary patch; use the normal path")
        counts.append((os.fsdecode(path), int(added), int(removed)))
    return counts


def check_size(counts: list[tuple[str, int, int]], config: FastTrackLimits) -> None:
    if sum(added + removed for _, added, removed in counts) > config.max_changed_lines:
        raise Refused("max_changed_lines exceeded")
    if len(counts) > config.max_files:
        raise Refused("max_files exceeded")
    check_paths([path for path, _, _ in counts], config)


def refused_path(path: str, config: FastTrackLimits) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) or path.startswith(pattern.rstrip("/") + "/")
               for pattern in config.refused_paths)


def check_paths(paths: list[str], config: FastTrackLimits) -> None:
    for path in paths:
        if refused_path(path, config):
            raise Refused(f"refused path: {path}")


def state_file() -> Path:
    return Path(os.environ.get("FAST_TRACK_STATE_DIR", str(Path.home() / ".local/state/fast-track"))) / "records.jsonl"


@contextmanager
def record_lock() -> Generator[None]:
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def push_record(value: object, path: Path) -> PushRecord:
    if not isinstance(value, dict):
        raise Refused(f"invalid fast-track record in {path}")
    fields = cast(dict[str, object], value)
    for key in ("patch_sha256", "unit", "commit", "why", "time", "review"):
        if key not in fields or not isinstance(fields[key], str):
            raise Refused(f"invalid fast-track record key {key} in {path}")
    # Older review rows contain only the public review fields.
    for key in ("repo", "review_pass"):
        if key not in fields:
            fields[key] = ""
    if "paths" not in fields:
        fields["paths"] = []
    if (not isinstance(fields["repo"], str) or not isinstance(fields["review_pass"], str)
            or not isinstance(fields["paths"], list)
            or any(not isinstance(item, str) for item in cast(list[object], fields["paths"]))
            or fields["review"] not in ("pending", "reviewed")):
        raise Refused(f"invalid fast-track record in {path}")
    return cast(PushRecord, cast(object, fields))


def records() -> list[PushRecord]:
    path = state_file()
    if not path.exists():
        return []
    return [push_record(cast(object, json.loads(line)), path) for line in path.read_text().splitlines()]


def read_attempt(path: Path) -> PushAttempt:
    value = cast(object, json.loads(path.read_text()))
    if not isinstance(value, dict):
        raise Refused(f"invalid fast-track attempt in {path}")
    fields = cast(dict[str, object], value)
    snapshot = fields["restore"]
    if not isinstance(snapshot, dict):
        raise Refused(f"invalid restore snapshot in {path}")
    restore = cast(dict[str, object], snapshot)
    row = push_record(restore["record"], path)
    restore["record"] = row
    if "restore_closed" not in fields:
        fields["restore_closed"] = ""
    if (any(not isinstance(restore[key], str) for key in ("worktree_head", "worktree_tree", "index_tree"))
            or any(not isinstance(fields[key], str) for key in ("base", "production"))
            or fields["publication"] not in ("prepared", "published", "not_published")
            or fields["restore_closed"] not in ("", "ancestry", "explicit")
            or any(not isinstance(fields[key], bool) for key in ("restored", "promoted"))):
        raise Refused(f"invalid fast-track attempt in {path}")
    return cast(PushAttempt, cast(object, fields))


def attempts() -> list[tuple[Path, PushAttempt]]:
    folder = state_file().parent / "attempts"
    return [(path, read_attempt(path)) for path in sorted(folder.glob("*.json"))]


def save_attempt(path: Path, attempt: PushAttempt) -> None:
    write_text_atomic(path, json.dumps(attempt) + "\n")


def save_records(rows: list[PushRecord]) -> None:
    write_text_atomic(state_file(), "".join(json.dumps(row) + "\n" for row in rows))


def pending(runner: GitRunner, repo: Path, unit: str, settings_read: conf.ConfigRead) -> None:
    _ = reconcile(runner, repo, unit, settings_read=settings_read)
    with record_lock():
        rows = records()
    for row in rows:
        if row["unit"] == unit and row["review"] == "pending":
            print(f"\n## Fast-track {row['commit']} — {row['why']}\n")
            print(runner.git(repo, "show", "--format=fuller", "--binary", "--no-relative", row["commit"]))


def mark_reviewed(unit: str, commits: list[str], review_pass: str) -> None:
    if not commits or not review_pass:
        raise Refused("--mark-reviewed requires --commit and --pass")
    with record_lock():
        rows = records()
        for row in rows:
            if row["unit"] == unit and row["commit"] in commits and row["review"] == "pending":
                row["review"] = "reviewed"
                row["review_pass"] = review_pass
        save_records(rows)
        for path, attempt in attempts():
            row = attempt["restore"]["record"]
            if row["unit"] == unit and row["commit"] in commits and row["review"] == "pending":
                row["review"] = "reviewed"
                row["review_pass"] = review_pass
                save_attempt(path, attempt)


def wait_for_check_gate(process: process_supervisor.ManagedProcess[str], tree: Path, terminate: Callable[[], None], *,
                        limit_seconds: float, state: Path) -> int:
    # List 3065: the limit starts when the gate starts, so the wait in the build line does not count.
    deadline = time.monotonic() + limit_seconds
    try:
        status = process.wait(timeout=max(0, deadline - time.monotonic()))
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        with cancellation.defer_cleanup_signals():
            terminate()
            with suppress(subprocess.TimeoutExpired):
                _ = process.wait(timeout=GATE_CLEANUP_SECONDS)
            process.close()
            recover_check_gate(tree, state)
        if isinstance(error, KeyboardInterrupt):
            raise
        raise Refused(CHECK_LIMIT_REFUSAL) from error
    if time.monotonic() >= deadline:
        recover_check_gate(tree, state)
        raise Refused(CHECK_LIMIT_REFUSAL)
    return status


def recover_check_gate(tree: Path, state: Path) -> None:
    identity = hashlib.sha256(os.fsencode(tree.resolve())).hexdigest()
    recovery_directory = state / "active-runs" / identity
    if recovery_directory.is_dir():
        from scripts.production import gate as gate_runner
        from scripts.production.gate_modules import GateRefused

        try:
            gate_runner.recover_gate_directory(recovery_directory, own_directory=recovery_directory)
        except (OSError, GateRefused) as error:
            raise Refused(f"fast-track time limit; gate cleanup failed: {error}") from error


def run_check_gate(check: FastTrackGateCommand, limit_seconds: float) -> int:
    """Hold the placement and copy until the gate and its cleanup end. The limit covers only the gate run."""
    from scripts.build_queue.first_step import FirstStepRefused
    from scripts.copies import copies
    from scripts.production import land_runs

    args = copies.CopyArguments(repo=check.source, owner=check.owner)
    state = land_runs.state_dir().resolve()
    try:
        with copies.term_ends_run():
            return copies.run_copy(args, check.arguments, copies.CommittedSource(check.commit), copies.NO_MERGE,
                                   assignments={"GATE_STATE_DIR": str(state)},
                                   wait_for_gate=partial(wait_for_check_gate, limit_seconds=limit_seconds, state=state))
    except copies.RunTerminated as error:
        raise Refused("the queued fast check was stopped") from error
    except FirstStepRefused as error:
        raise Refused(" ".join(str(error).splitlines())) from error


def check_modules(repo: Path, commit: str, owner: str, modules: set[Path], imports: tuple[str, ...],
                  limit_seconds: float) -> None:
    from scripts.copies import copies
    from scripts.production import land_runs

    command = ["./scripts/lib/py", "scripts/production/gate.py", "--tests-only"]
    for module in sorted(modules):
        if not module.is_relative_to("scripts") or len(module.parts) < 3:
            raise Refused(f"test module must be in a suite folder under scripts/: {module}")
        command.extend(("--module", module.relative_to("scripts").as_posix()))
    script = Path(__file__).resolve()
    arguments = [str(script.parents[1] / "lib/py"), str(script), "check-gate",
                 str(repo), commit, owner, str(limit_seconds), "--", *command]
    environment = {key: value for key, value in os.environ.items() if key not in CHECK_ENV_EXCLUSIONS}
    environment["GATE_STATE_DIR"] = str(land_runs.state_dir().resolve())
    _ = environment.pop(FAST_TRACK_IMPORTS, None)
    if imports:
        environment[FAST_TRACK_IMPORTS] = json.dumps(imports)
    try:
        with copies.term_ends_run():
            status = copies.wait_command_child(lambda: process_supervisor.launch(
                arguments, env=environment, pass_fds=COMMAND_LOCKS.get(), text=True))
    except copies.RunTerminated as error:
        raise Refused("the queued fast check was stopped") from error
    if status == CHECK_LIMIT_STATUS:
        raise Refused(CHECK_LIMIT_REFUSAL)
    if status:
        raise CheckFailed


def fast_check(repo: Path, commit: str, owner: str, paths: list[str], config: FastTrackLimits) -> None:
    check_paths(paths, config)
    python_paths = [Path(p) for p in paths if p.endswith(".py")]
    try:
        imports = read_import_paths([p.as_posix() for p in python_paths if (repo / p).is_file()])
    except ValueError as error:
        raise Refused(str(error)) from error
    modules: set[Path] = set()
    for path in python_paths:
        if path.name.startswith("test_") and (repo / path).is_file():
            modules.add(path)
        for pattern in (f"test_{path.stem}.py", f"test_{path.stem}_*.py"):
            modules.update(p.relative_to(repo) for p in (repo / path.parent).glob(pattern))
    if modules or imports:
        check_modules(repo, commit, owner, modules, imports, config.check_time_limit_seconds)


def drop_recovery_refs(runner: GitRunner, repo: Path, prefix: str) -> None:
    _ = runner.git(repo, "update-ref", "--stdin", input=recovery_ref_deletes(prefix).encode())


def recovery_ref_deletes(prefix: str) -> str:
    return "".join(f"delete {prefix}/{name}\n" for name in ("head", "index", "worktree", "commit"))


@contextmanager
def select_patch(runner: GitRunner, repo: Path, paths: list[str]) -> Generator[SelectedPatch]:
    """Protect the selection until durable attempts protect the same objects."""
    prefix = f"refs/fast-track/selections/{uuid4().hex}"
    try:
        head = runner.git(repo, "rev-parse", "HEAD").strip()
        index = runner.git(repo, "write-tree").strip()
        commands = f"update {prefix}/head {head}\nupdate {prefix}/index {index}\n"
        _ = runner.git(repo, "update-ref", "--stdin", input=commands.encode())
        patch = patch_for(runner, repo, paths)
        if runner.git(repo, "rev-parse", "HEAD").strip() != head:
            raise Refused("HEAD changed while selecting the patch; retry the command")
        with build_folders.tool_folder("fast-track-restore-index") as temporary:
            environment = {**os.environ, "GIT_INDEX_FILE": str(temporary / "index")}
            _ = runner.git(repo, "read-tree", head, environment=environment)
            if patch:
                result = runner.run_bytes(repo, "apply", "--cached", input=patch, environment=environment)
                if result.returncode:
                    raise Refused(result.stderr.decode(errors="replace"))
            tree = runner.git(repo, "write-tree", environment=environment).strip()
        _ = runner.git(repo, "update-ref", prefix + "/worktree", tree)
        yield SelectedPatch(patch, head, tree, index, prefix)
    finally:
        drop_recovery_refs(runner, repo, prefix)


def prepare_attempt(runner: GitRunner, repo: Path, row: PushRecord, selection: SelectedPatch, base: str, production: str, candidate_source: Path) -> Path:
    intent = PushIntent(record=row, worktree_head=selection.worktree_head, worktree_tree=selection.worktree_tree,
                        index_tree=selection.index_tree)
    identity = json.dumps([row["unit"], str(repo.resolve()), row["commit"]]).encode()
    path = state_file().parent / "attempts" / (hashlib.sha256(identity).hexdigest() + ".json")
    with record_lock():
        # Retrying this candidate must retain its original restore snapshot.
        new = not path.exists()
        commands = ""
        if new:
            prefix = f"refs/fast-track/attempts/{path.stem}"
            # Retain the candidate before the attempt becomes durable.
            _ = runner.git(repo, "fetch", "--no-tags", str(candidate_source),
                           f"{row['commit']}:{prefix}/commit")
            snapshots = (("head", selection.worktree_head), ("index", selection.index_tree),
                         ("worktree", selection.worktree_tree))
            commands = "".join(f"update {prefix}/{name} {target}\n" for name, target in snapshots)
        # The attempt refs take over from the selection refs in one transaction.
        commands += recovery_ref_deletes(selection.recovery_ref_prefix)
        _ = runner.git(repo, "update-ref", "--stdin", input=commands.encode())
        if new:
            attempt = PushAttempt(restore=intent, base=base, production=production,
                                  publication="prepared", restored=False, restore_closed="", promoted=False)
            save_attempt(path, attempt)
    return path


def files_at(runner: GitRunner, repo: Path, trees: list[str], paths: list[str]) -> dict[tuple[str, str], FileState]:
    """Read each path in each tree with one Git process."""
    names = [(tree, path) for tree in dict.fromkeys(trees) for path in paths]
    request = b"".join(os.fsencode(f"{tree}:{path}") + b"\0" for tree, path in names)
    result = runner.run_bytes(repo, "cat-file", "--batch=%(objectmode) %(objecttype) %(objectsize)", "-z", input=request)
    if result.returncode:
        raise Refused(result.stderr.decode(errors="replace"))
    output, offset = result.stdout, 0
    states: dict[tuple[str, str], FileState] = {}
    for name in names:
        end = output.index(b"\n", offset)
        header, offset = output[offset:end], end + 1
        if header.endswith(b" missing"):
            states[name] = FileState()
            continue
        mode, kind, size = header.decode().split()
        content, offset = output[offset:offset + int(size)], offset + int(size) + 1
        if kind not in ("tree", "blob"):
            raise Refused(f"cannot restore {kind} entry {name[1]}")
        states[name] = FileState(mode) if kind == "tree" else FileState(mode, content)
    return states


def worktree_file(path: Path) -> FileState:
    try:
        if path.is_symlink():
            return FileState("120000", os.fsencode(os.readlink(path)))
        if path.is_dir():
            return FileState("040000")
        if path.is_file():
            return FileState("100755" if path.stat().st_mode & 0o111 else "100644", path.read_bytes())
    except (FileNotFoundError, NotADirectoryError):
        pass
    return FileState()


def restore_prepared(runner: GitRunner, repo: Path, intent: PushIntent) -> None:
    row = intent["record"]
    head = intent["worktree_head"]
    if runner.git(repo, "rev-parse", "HEAD").strip() != head:
        raise PublishedFailure("pushed patch, but HEAD changed; kept worktree edits")
    index = runner.git(repo, "write-tree").strip()
    restore: list[str] = []
    remove: list[str] = []
    states = files_at(runner, repo, [head, intent["worktree_tree"], index, intent["index_tree"]], row["paths"])
    # Validate the whole restore before changing a path. A prior stop may have
    # restored any subset; a later edit must stay in both the index and worktree.
    for path in row["paths"]:
        baseline = states[head, path]
        published = states[intent["worktree_tree"], path]
        current = worktree_file(repo / path)
        staged = states[index, path]
        original_index = states[intent["index_tree"], path]
        allowed_worktree = (baseline, published, FileState()) if baseline.mode == "040000" else (baseline, published)
        if current not in allowed_worktree or staged not in (baseline, published, original_index):
            raise PublishedFailure(f"pushed patch, but {path} changed; kept worktree edits")
        if baseline.mode in ("", "040000"):
            if staged.mode not in ("", "040000") or current == published and current.mode not in ("", "040000"):
                remove.append(path)
        elif current != baseline or staged != baseline:
            restore.append(path)
    # Remove added leaves before restoring tracked children of a replaced folder.
    for path in remove:
        _ = runner.git(repo, "update-index", "--force-remove", "--", path)
        if not (repo / path).is_dir():
            (repo / path).unlink(missing_ok=True)
    for path in restore:
        _ = runner.git(repo, "restore", "--source=" + head, "--staged", "--worktree", "--", path)



def contains_commit(runner: GitRunner, repo: Path, commit: str, target: str) -> bool:
    # A prepared attempt that never pushed may exist only in its discarded clone.
    exists = runner.run_bytes(repo, "cat-file", "-e", commit + "^{commit}")
    if exists.returncode:
        return False
    result = runner.run(repo, "merge-base", "--is-ancestor", commit, target)
    if result.returncode not in (0, 1):
        raise Refused(failure_detail(result))
    return result.returncode == 0


def is_on_main(runner: GitRunner, repo: Path, commit: str) -> bool:
    return contains_commit(runner, repo, commit, "origin/main")


def same_selection(paths: list[str], recorded: list[str]) -> bool:
    return (all(any(p == name or p.startswith(name + "/") for p in recorded) for name in paths)
            and all(any(p == name or p.startswith(name + "/") for name in paths) for p in recorded))


def selections_overlap(paths: tuple[str, ...], recorded: list[str]) -> bool:
    return any(p == name or p.startswith(name + "/") or name.startswith(p + "/")
               for p in paths for name in recorded)


def close_restore(runner: GitRunner, repo: Path, unit: str, identity: str) -> None:
    with record_lock():
        selected = [(path, attempt) for path, attempt in attempts()
                    if path.stem == identity and attempt["restore"]["record"]["unit"] == unit
                    and attempt["restore"]["record"]["repo"] == str(repo)]
        if not selected:
            raise Refused(f"no fast-track attempt {identity} for {unit} in {repo}")
        path, attempt = selected[0]
        if not attempt["restore_closed"]:
            attempt["restore_closed"] = "explicit"
            save_attempt(path, attempt)
        drop_recovery_refs(runner, repo, f"refs/fast-track/attempts/{path.stem}")
    print(f"automatic restore closed for {identity}")


def reconcile(runner: GitRunner, repo: Path, unit: str, *, finish: bool = False, paths: tuple[str, ...] = (),
              published_commit: str = "", settings_read: conf.ConfigRead) -> str:
    """Publish review rows first; only command recovery restores and promotes."""
    with record_lock():
        selected = [(path, attempt) for path, attempt in attempts()
                    if attempt["restore"]["record"]["unit"] == unit
                    and attempt["restore"]["record"]["repo"] == str(repo)
                    and (not published_commit or attempt["restore"]["record"]["commit"] == published_commit)]
    if not selected:
        return ""
    fetch_main(runner, repo, settings_read)
    with runner.reconcile_reads():
        recovered = ""
        # Old attempts finish before new attempts; the snapshots remain immutable.
        selected.sort(key=lambda entry: entry[1]["restore"]["record"]["time"])
        for selected_attempt in selected:
            path = selected_attempt[0]
            with record_lock():
                attempt = read_attempt(path)
                row = attempt["restore"]["record"]
                if not is_on_main(runner, repo, row["commit"]):
                    if runner.git(repo, "rev-parse", "origin/main").strip() != attempt["base"]:
                        # List 2607: main moved past the base without the commit, so the push never landed.
                        # A failed main read after the push kept its entries; this step takes them back.
                        if attempt["publication"] != "not_published":
                            take_back(row["commit"], attempt["production"])
                        attempt["publication"] = "not_published"
                        save_attempt(path, attempt)
                    continue
                attempt["publication"] = "published"
                rows = records()
                published = next((entry for entry in rows if entry["commit"] == row["commit"]), None)
                if published is None:
                    rows.append(row)
                    save_records(rows)
                else:
                    row["review"] = published["review"]
                    row["review_pass"] = published["review_pass"]
                save_attempt(path, attempt)
                if not attempt["restore_closed"] and contains_commit(runner, repo, row["commit"], "HEAD"):
                    attempt["restore_closed"] = "ancestry"
                    attempt["restored"] = True
                    save_attempt(path, attempt)
                if attempt["restore_closed"]:
                    drop_recovery_refs(runner, repo, f"refs/fast-track/attempts/{path.stem}")
                if not finish:
                    continue
                matches = bool(paths) and same_selection(list(paths), row["paths"])
                overlap = selections_overlap(paths, row["paths"])
                unfinished = (not attempt["restored"] and not attempt["restore_closed"]) or not attempt["promoted"]
                patch = patch_for(runner, repo, list(paths)) if matches else b""
                repeat = matches and (not patch or hashlib.sha256(patch).hexdigest() == row["patch_sha256"])
                if not unfinished and not repeat:
                    continue
                try:
                    if overlap and not attempt["restore_closed"] and (not attempt["restored"] or (repeat and patch)):
                        try:
                            restore_prepared(runner, repo, attempt["restore"])
                        except (PublishedFailure, Refused, OSError, ValueError) as error:
                            command = shlex.join([sys.executable, str(Path(__file__).resolve()), "--unit", unit,
                                                  "--close-restore", path.stem])
                            raise PublishedFailure(f"{error}; retire automatic restore with: {command}") from error
                        attempt["restored"] = True
                        save_attempt(path, attempt)
                    if not attempt["promoted"] or repeat:
                        promote(attempt["production"], repo, row["commit"], unit)
                        attempt["promoted"] = True
                        save_attempt(path, attempt)
                except (PublishedFailure, Refused, OSError, ValueError) as error:
                    if overlap:
                        raise PublishedFailure(str(error)) from error
                    detail = " ".join(str(error).splitlines())
                    print(f"fast-track attempt {path.stem} remains pending: {detail}", file=sys.stderr)
                    continue
                if not overlap and not attempt["restored"] and not attempt["restore_closed"]:
                    print(f"fast-track attempt {path.stem} remains pending: automatic restore needs an overlapping request",
                          file=sys.stderr)
                if matches:
                    recovered = row["commit"]
        return recovered


def promote(production: str, repo: Path, commit: str, unit: str) -> None:
    from scripts.production import checkpoint_gate, merge_checkpoint, production_doc, promotion as publication

    try:
        destinations = production_doc.promotion_from_doc(production_doc.read_production(production).doc.read_text().splitlines())
        _ = merge_checkpoint.promote_targets(destinations, "main", commit, source=repo,
                                             approval=publication.FastTrackInstall(), label=f"fast-track {unit}")
    except (checkpoint_gate.Stop, production_doc.Refusal) as error:
        raise PublishedFailure(str(error)) from error


def commit_identity(runner: GitRunner, repo: Path) -> list[str]:
    """Read the checkout's author name and email with one Git process, as options for the copy's commit."""
    result = runner.run(repo, "config", "--get-regexp", r"^user\.(name|email)$")
    if result.returncode not in (0, 1):
        raise Refused(failure_detail(result))
    # The last value wins, as with `git config --get`.
    values = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
    options: list[str] = []
    for key in ("user.name", "user.email"):
        if not values.get(key, "").strip():
            raise Refused(f"git config {key} is not set")
        options += ["-c", f"{key}={values[key].strip()}"]
    return options


def landed_after_all(runner: GitRunner, copy: Path, commit: str) -> bool:
    """Whether main has the commit, read again from origin.

    A failed read counts as on main, so the entries and the record stay (Opus read tip 2c, point 2): the remote
    can hold a push whose reply the client lost, and an entry too many is a smaller fault than a change with none.
    """
    try:
        _ = runner.git(copy, "fetch", "origin", "main")
        return is_on_main(runner, copy, commit)
    except (Refused, OSError, subprocess.SubprocessError) as error:
        print(f"fast-track: {commit[:10]}: main cannot be read, so its entries and record stay: {error}",
              file=sys.stderr, flush=True)
        return True


def _on_owner(step: str, *arguments: str) -> None:
    """Write the records of a Mac commit on natedev, which holds the List and the change lists."""
    if staff.record_command(__file__, [RECORDS, step, *arguments], main):
        raise Refused(f"{staff.OWNER_MACHINE} did not complete the {step} step for this commit")


def _owner_checkout(repo: Path) -> str:
    """Name the main working tree of this repository, which has the same place in both home folders."""
    from scripts.lib import main_push_lock

    return staff.owner_path(main_push_lock.common_directory(repo).parent)


def save_delivery(runner: GitRunner, repo: Path, copy: Path, commit: str, base: str, subject: str) -> None:
    from scripts.production import merge_records

    if not staff.is_owner():
        _on_owner("delivery", commit, base, _owner_checkout(repo), f"mac:{copy}")
        return
    try:
        _ = merge_records.record_delivery(copy, merge_records.DeliveryKind.FAST_TRACK, commit, base, commit,
                                          "main", subject=subject or runner.git(copy, "log", "-1", "--format=%B", commit).strip())
    except merge_records.MergeRecordRefused as error:
        raise Refused(str(error)) from error


def add_changes(repo: Path, copy: Path, production: str, commit: str) -> None:
    from scripts.production import production_doc, promotion as publication

    if not staff.is_owner():
        _on_owner("changes", commit, production, _owner_checkout(repo))
        return
    publication.add_changes(copy, production_doc.read_production(production).doc, "main", commit)


def records_command(arguments: list[str]) -> int:
    """Do one record step for the Mac. The commit is not on main yet, so natedev fetches it from the Mac copy."""
    from scripts.production import checkpoint_gate, production_doc

    runner = GitRunner()
    try:
        match arguments:
            case ["delivery", commit, base, repo, source]:
                checkout = Path(repo).expanduser()
                fetch_main(runner, checkout, conf.read("fast_track"))
                _ = runner.git(checkout, "fetch", "-q", "--no-write-fetch-head", source, commit)
                save_delivery(runner, checkout, checkout, commit, base, "")
            case ["changes", commit, production, repo]:
                checkout = Path(repo).expanduser()
                add_changes(checkout, checkout, production, commit)
            case ["take-back", commit, production]:
                take_back(commit, production)
            case _:
                raise Refused("invalid record step")
        return 0
    except (Refused, checkpoint_gate.Stop, production_doc.Refusal, OSError, ValueError) as error:
        print(f"fast-track: {error}", file=sys.stderr)
        return 2


def take_back(commit: str, production: str) -> None:
    """List 2607 (Opus read point 4): a commit that never reached main takes its entries off, then its record.

    A failed take-back keeps the record, so the entry still names a delivery and a later take-back finds it.
    """
    from scripts.production import change_review, delivery_store, production_doc

    if not staff.is_owner():
        try:
            _on_owner("take-back", commit, production)
        except Refused as error:
            print(f"fast-track: {commit[:10]}: its record stays: {error}", file=sys.stderr, flush=True)
        return
    try:
        taken = change_review.remove_changes(commit, production_doc.read_production(production).doc)
    except (change_review.ChangeReviewError, production_doc.Refusal, OSError) as error:
        print(f"fast-track: {commit[:10]}: the change was not taken off its item; its record stays: {error}",
              file=sys.stderr, flush=True)
        return
    delivery_store.discard(commit, commit)
    if taken:
        print(f"fast-track: {commit[:10]} did not reach main; taken off: {', '.join(taken)}", flush=True)


def push_patch(runner: GitRunner, repo: Path, production: str, unit: str, why: str, paths: list[str],
               selection: SelectedPatch, config: FastTrackLimits, settings_read: conf.ConfigRead) -> str:
    # Only a push loads the copy, gate and land code; --pending and --mark-reviewed start without it.
    from scripts.copies import copies
    from scripts.lib import land_main, main_push_lock
    from scripts.production import change_record_alert, change_review, checkpoint_gate, merge_records

    message = f"fast-track({unit}): {why}\n\nFast-Track: {unit}"
    work_item = change_review.fast_track_work_item(why)
    if isinstance(work_item, change_review.WorkListItem):
        message += f"\n{change_review.WORK_ITEM_TRAILER}: {work_item.identity}"
    elif not change_review.named_work_items((), (why,)):
        raise Refused(merge_records.refusal(merge_records.DeliveryKind.FAST_TRACK, "this patch"))
    patch = selection.patch
    digest = hashlib.sha256(patch).hexdigest()
    with build_folders.tool_folder("fast-track") as temporary:
        fetch_main(runner, repo, settings_read)
        owner = copies.source_owner(repo)
        with copies.standing(owner, repo, copies.CommittedSource("origin/main"), step="fast-track") as copy:
            _ = runner.git(copy, "remote", "set-url", "origin", runner.git(repo, "remote", "get-url", "origin").strip())
            identity = commit_identity(runner, repo)
            patch_file = temporary / "fix.patch"
            _ = patch_file.write_bytes(patch)
            for _attempt in range(config.max_push_attempts):
                _ = reconcile(runner, repo, unit, settings_read=settings_read)
                _ = runner.git(copy, "fetch", "origin", "main")
                base = runner.git(copy, "rev-parse", "origin/main").strip()
                _ = runner.git(copy, "checkout", "--detach", "--force", base)
                _ = runner.git(copy, "clean", "-ffdq")
                _ = runner.git(copy, "apply", "--3way", str(patch_file))
                _ = runner.git(copy, *identity, "commit", "-m", message)
                commit = runner.git(copy, "rev-parse", "HEAD").strip()
                fast_check(copy, commit, owner, paths, config)
                save_delivery(runner, repo, copy, commit, base, message)
                landed_here = False
                try:
                    row = PushRecord(patch_sha256=digest, unit=unit, commit=commit, why=why,
                                     time=datetime.now(UTC).isoformat(), review="pending", repo=str(repo),
                                     paths=paths, review_pass="")
                    _ = prepare_attempt(runner, repo, row, selection, base, production, copy)
                    try:
                        with main_push_lock.main_push_lock(repo):
                            _ = runner.git(copy, "fetch", "origin", "main")
                            if runner.git(copy, "rev-parse", "origin/main").strip() != base:
                                continue
                            add_changes(repo, copy, production, commit)
                            landed = land_main.land(copy, commit)
                            print(land_main.hook_report(landed.hook), flush=True)
                    except checkpoint_gate.Stop as error:
                        raise Refused(str(error)) from error
                    except land_main.LandError as error:
                        # A writer outside the shared lock can move origin during push.
                        _ = runner.git(copy, "fetch", "origin", "main")
                        if not is_on_main(runner, copy, commit):
                            _ = reconcile(runner, repo, unit, settings_read=settings_read)
                            if runner.git(copy, "rev-parse", "origin/main").strip() != base:
                                continue
                            raise Refused(str(error)) from error
                    landed_here = True
                finally:
                    # A landed push that then failed is on main: its record and entry stay (review finding 3).
                    if not landed_here and not landed_after_all(runner, copy, commit):
                        take_back(commit, production)
                try:
                    _ = reconcile(runner, repo, unit, finish=True, paths=tuple(paths), published_commit=commit, settings_read=settings_read)
                except (Refused, OSError, ValueError, KeyError) as error:
                    raise PublishedFailure(str(error)) from error
                # List 2607 plan A: the count runs at the end of each push to main, and alerts the duty holder once.
                # The Mac has no List and no records to count. The next push from natedev counts this commit.
                if staff.is_owner():
                    change_record_alert.check(repo)
                return commit
    _ = reconcile(runner, repo, unit, settings_read=settings_read)
    raise Refused("max_push_attempts exceeded; use the normal path")


def main(argv: list[str] | None = None) -> int:
    if argv is None and sys.argv[1:2] == ["check-gate"]:
        check = fast_track_gate_command(sys.argv)
        if not isinstance(check, FastTrackGateCommand):
            print("fast-track: invalid gate command", file=sys.stderr)
            return 2
        try:
            limit_seconds = float(check.limit_seconds)
            if not math.isfinite(limit_seconds) or limit_seconds <= 0:
                raise Refused("invalid gate time limit")
            status = run_check_gate(check, limit_seconds)
            if status:
                raise Refused(f"fast check failed (exit {status}): {' '.join(check.arguments)}")
            return 0
        except (Refused, CopyError, OSError, ValueError) as error:
            if str(error) == CHECK_LIMIT_REFUSAL:
                return CHECK_LIMIT_STATUS
            print(f"fast-track: {error}", file=sys.stderr)
            return 2
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == [RECORDS]:
        return records_command(arguments[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--unit", required=True)
    _ = parser.add_argument("--production", default="")
    _ = parser.add_argument("--why", default="")
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--pending", action="store_true")
    _ = mode.add_argument("--mark-reviewed", action="store_true")
    _ = mode.add_argument("--close-restore", metavar="ATTEMPT", default="",
                          help="retire automatic restore for this attempt; keep edits and pending review")
    _ = parser.add_argument("--pass", dest="review_pass", default="")
    _ = parser.add_argument("--commit", action="append", default=[], type=str)
    _ = parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv, namespace=FastTrackArguments())
    runner = GitRunner()
    try:
        repo = Path(runner.git(Path.cwd(), "rev-parse", "--show-toplevel").strip()).resolve()
        if args.pending:
            pending(runner, repo, args.unit, conf.read("fast_track"))
            return 0
        if args.mark_reviewed:
            mark_reviewed(args.unit, args.commit, args.review_pass)
            return 0
        if args.close_restore:
            close_restore(runner, repo, args.unit, args.close_restore)
            return 0
        if not args.production or not args.paths or not args.why.strip() or any(c in args.why for c in "\r\n"):
            raise Refused("--production, a one-line --why, and file paths are required")
        from scripts.production.production_doc import read_production
        _ = read_production(args.production)
        settings_read = conf.read("fast_track")
        config = limits(settings_read)
        paths = selected_paths(repo, args.paths, config)
        recovered = reconcile(runner, repo, args.unit, finish=True, paths=tuple(paths), settings_read=settings_read)
        with select_patch(runner, repo, paths) as selection:
            patch = selection.patch
            if recovered and not patch:
                print(f"already on main at {recovered[:12]}")
                return 0
            if not patch:
                raise Refused("no change")
            counts = patch_counts(runner, repo, patch)
            paths = [path for path, _, _ in counts]
            check_size(counts, config)
            commit = push_patch(runner, repo, args.production, args.unit, args.why.strip(), paths, selection, config, settings_read)
        print(f"fast-track {args.unit} pushed main at {commit[:12]}")
        return 0
    except CheckFailed:
        return 2
    except (Refused, PublishedFailure, CopyError, OSError, ValueError, KeyError) as error:
        print(f"fast-track: {error}", file=sys.stderr)
        return 1 if isinstance(error, PublishedFailure) else 2


if __name__ == "__main__":
    if PINS_CODE:
        from scripts.production.gate import pin_checkout_code

        pin_checkout_code()
    raise SystemExit(main())
